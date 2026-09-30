from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.cells import MAX_DEVELOPMENT_ISSUE_LANES
from hermes_orchestrator.dashboard_sources import _work_graph_fact_or_missing
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.project_work_graph import (
    WorkGraph,
    WorkGraphStore,
    WorkNode,
    build_graph,
    issue_node_id,
    packet_node_id,
    roadmap_node_id,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.scheduler import (
    DispatchSelection,
    Scheduler,
    graph_snapshot,
    select_dispatch,
)
from tests.test_project_work_graph import PROJECT, seed_issue, seed_packet


@dataclass(frozen=True)
class FakeSnapshot:
    pressure: str
    can_admit: bool


@pytest.fixture
def database(tmp_path: Path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def queue_service(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {"demo", "other"})


def admit(queue: QueueService, issue_id: str, project: str, priority: int) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=project,
            linear_priority=priority,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


def test_observe_mode_never_dispatches(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(queue_service, mode="observe")

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert actions
    assert all(action.execute is False for action in actions)


def test_one_lead_per_project(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    admit(queue_service, "ENG-8", "demo", 2)
    scheduler = Scheduler(queue_service, mode="observe")

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    starts = [action for action in actions if action.kind == "start_project_cell"]
    assert len(starts) == 1
    assert starts[0].project_key == "demo"
    assert starts[0].issue_id == "ENG-7"


def test_active_project_does_not_plan_second_lead(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(queue_service, mode="observe", active_projects={"demo"})

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert not any(action.kind == "start_project_cell" for action in actions)


def test_active_project_plans_issue_for_existing_lead(
    queue_service: QueueService,
) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(queue_service, mode="active", active_projects={"demo"})

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.issue_id, action.execute) for action in actions] == [
        ("resume_project_cell", "ENG-7", True)
    ]


def test_red_pressure_plans_no_new_work(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(queue_service, mode="observe")

    actions = scheduler.plan(FakeSnapshot(pressure="red", can_admit=False))

    assert not any(action.kind.startswith("start_") for action in actions)
    assert actions[0].kind == "admission_blocked"
    assert actions[0].evidence == {"pressure": "red"}


def test_scheduler_uses_timezone_aware_ranking_time(
    queue_service: QueueService,
) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(
        queue_service,
        mode="observe",
        now=lambda: datetime(2026, 8, 26, tzinfo=UTC),
    )

    assert scheduler.plan(FakeSnapshot("green", True))[0].issue_id == "ENG-7"


def test_active_project_still_plans_next_ready_issue_with_other_lanes_occupying(
    queue_service: QueueService,
) -> None:
    """INFRA-219 R6 (Sol correction 110ed759): the scheduler's per-project
    dedup within one ``plan()`` cycle (``plan_key`` in :meth:`Scheduler.plan`)
    is a one-action-per-cycle throttle on the SAME lead cell's next turn, not
    a "no more than one issue may ever occupy this project" rule -- that
    occupancy bound now lives, bounded to
    ``hermes_orchestrator.cells.MAX_DEVELOPMENT_ISSUE_LANES``, in
    ``cells.py``'s dispatch/activation path. ``list_ranked`` (``queue.py``)
    already only ever returns QUEUED/BLOCKED issues, so an issue this test
    moves to ``IN_DEVELOPMENT`` -- simulating one of several concurrently
    occupying development-lane issues for project "demo" -- is invisible to
    ranking, and the scheduler must still surface the next ready issue for
    that same active project to resume/dispatch, exactly as it would with
    only one lane in flight.
    """

    admit(queue_service, "ENG-7", "demo", 1)
    queue_service.transition(
        "ENG-7",
        IssueState.IN_DEVELOPMENT,
        actor="operator",
        reason="already occupying one development lane",
    )
    admit(queue_service, "ENG-8", "demo", 2)
    scheduler = Scheduler(queue_service, mode="active", active_projects={"demo"})

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.issue_id, action.execute) for action in actions] == [
        ("resume_project_cell", "ENG-8", True)
    ]


def test_multiple_ready_issues_for_active_project_plan_exactly_one_per_cycle(
    queue_service: QueueService,
) -> None:
    """INFRA-219 R6: cell topology is unchanged by this packet -- one
    development lead cell per project still exists (item 6 of the packet),
    coordinating however many issue lanes are occupying underneath it. A
    single ``plan()`` cycle therefore still proposes exactly one next turn
    per project (the highest-ranked ready issue), never one action per
    queued issue -- planning multiple concurrent lanes happens over
    successive dispatches/cycles, not by fanning out cells per issue.
    """

    admit(queue_service, "ENG-7", "demo", 1)
    admit(queue_service, "ENG-8", "demo", 2)
    admit(queue_service, "ENG-9", "demo", 3)
    scheduler = Scheduler(queue_service, mode="active", active_projects={"demo"})

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    starts = [action for action in actions if action.kind == "resume_project_cell"]
    assert len(starts) == 1
    assert starts[0].issue_id == "ENG-7"


def test_live_cell_without_ready_pair_is_held(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(
        queue_service,
        mode="active",
        active_projects={"demo"},
        ready_pairs=frozenset(),
    )

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.execute) for action in actions] == [
        ("pair_not_ready", False)
    ]
    assert not any(
        action.kind in {"resume_project_cell", "start_project_cell"}
        for action in actions
    )
    assert actions[0].project_key == "demo"
    assert actions[0].evidence == {"project_key": "demo"}


def test_ready_pair_resumes_as_before(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(
        queue_service,
        mode="active",
        active_projects={"demo"},
        ready_pairs={"demo"},
    )

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.issue_id, action.execute) for action in actions] == [
        ("resume_project_cell", "ENG-7", True)
    ]


def test_scheduler_without_ready_pairs_is_unchanged(
    queue_service: QueueService,
) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(queue_service, mode="active", active_projects={"demo"})

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.issue_id, action.execute) for action in actions] == [
        ("resume_project_cell", "ENG-7", True)
    ]


def test_yellow_pressure_admits_only_priority_one_work(
    queue_service: QueueService,
) -> None:
    from dataclasses import dataclass

    from hermes_orchestrator.domain import AdmissionRequest

    @dataclass(frozen=True)
    class YellowSnapshot:
        pressure: str = "yellow"
        can_admit: bool = False
        admission_max_priority: int | None = 1

    queue_service.admit(
        AdmissionRequest("ENG-1", "demo", 1, "operator", "i-1")
    )
    queue_service.admit(
        AdmissionRequest("ENG-2", "other", 3, "operator", "i-2")
    )
    actions = Scheduler(queue_service, mode="active").plan(YellowSnapshot())
    kinds = [(action.kind, action.issue_id) for action in actions]
    assert kinds == [("start_project_cell", "ENG-1"), ("admission_limited", None)]
    assert actions[-1].evidence["held_issues"] == ["ENG-2"]
    assert actions[-1].execute is False


def test_paused_project_plans_nothing_while_other_project_is_planned(
    queue_service: QueueService,
) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    admit(queue_service, "ENG-8", "other", 1)
    scheduler = Scheduler(
        queue_service, mode="observe", paused_projects=lambda: frozenset({"demo"})
    )

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    starts = [
        (action.project_key, action.issue_id)
        for action in actions
        if action.kind == "start_project_cell"
    ]
    assert starts == [("other", "ENG-8")]
    assert not any(action.project_key == "demo" for action in actions)


def test_paused_project_is_planned_again_after_resume(
    queue_service: QueueService,
) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    paused: set[str] = {"demo"}
    scheduler = Scheduler(
        queue_service, mode="observe", paused_projects=lambda: frozenset(paused)
    )

    held_actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))
    assert not any(action.project_key == "demo" for action in held_actions)

    paused.clear()
    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.issue_id) for action in actions] == [
        ("start_project_cell", "ENG-7")
    ]


def test_freshly_admitted_issue_in_paused_project_is_not_planned(
    queue_service: QueueService,
) -> None:
    scheduler = Scheduler(
        queue_service, mode="observe", paused_projects=lambda: frozenset({"demo"})
    )

    # The issue is admitted AFTER the project is already paused.
    admit(queue_service, "ENG-9", "demo", 1)

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert not any(action.issue_id == "ENG-9" for action in actions)


def test_scheduler_without_paused_projects_is_unchanged(
    queue_service: QueueService,
) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(queue_service, mode="active", active_projects={"demo"})

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.issue_id, action.execute) for action in actions] == [
        ("resume_project_cell", "ENG-7", True)
    ]


# ---------------------------------------------------------------------------
# INFRA-330: a durable system wind-down/off holds ALL admission.
# ---------------------------------------------------------------------------


def test_system_held_plans_only_admission_blocked(
    queue_service: QueueService,
) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    admit(queue_service, "ENG-8", "other", 1)
    scheduler = Scheduler(
        queue_service,
        mode="active",
        active_projects={"demo"},
        system_hold=lambda: "system is winding_down (intent off): shift over",
    )

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert len(actions) == 1
    action = actions[0]
    assert action.kind == "admission_blocked"
    assert action.execute is False
    assert "winding_down" in action.reason
    assert action.evidence == {"system": "held"}


def test_system_allowed_plans_unchanged(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    scheduler = Scheduler(
        queue_service,
        mode="active",
        active_projects={"demo"},
        system_hold=lambda: None,
    )

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))

    assert [(action.kind, action.issue_id, action.execute) for action in actions] == [
        ("resume_project_cell", "ENG-7", True)
    ]


def test_system_hold_toggles_across_plan_calls(queue_service: QueueService) -> None:
    admit(queue_service, "ENG-7", "demo", 1)
    held = {"reason": "system is off (intent off): shift over"}
    scheduler = Scheduler(
        queue_service,
        mode="active",
        active_projects={"demo"},
        system_hold=lambda: held["reason"],
    )

    blocked = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))
    assert [action.kind for action in blocked] == ["admission_blocked"]

    held["reason"] = None
    resumed = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))
    assert [(action.kind, action.issue_id, action.execute) for action in resumed] == [
        ("resume_project_cell", "ENG-7", True)
    ]


# ---------------------------------------------------------------------------
# INFRA-253: select_dispatch / graph_snapshot -- pure dispatch selection
# over an already-built WorkGraph.
# ---------------------------------------------------------------------------


def _node(
    node_id: str,
    kind: str,
    *,
    claims: tuple[str, ...] = (),
    priority: int | None = None,
    dispatch_eligible: bool = True,
    parked_reason: str | None = None,
    project_key: str = "demo",
    issue_id: str | None = None,
    title: str | None = None,
    state: str = "ready",
    owner_role: str | None = None,
    owner_session: str | None = None,
    prerequisites: tuple[str, ...] = (),
    dependency_ready: bool = True,
    authorized: bool = True,
    optional: bool = False,
    execution_node: str | None = None,
) -> WorkNode:
    return WorkNode(
        node_id=node_id,
        kind=kind,
        project_key=project_key,
        issue_id=issue_id,
        title=title or node_id,
        deliverable=None,
        state=state,
        authorized=authorized,
        optional=optional,
        owner_role=owner_role,
        owner_session=owner_session,
        claims=claims,
        prerequisites=prerequisites,
        dependency_ready=dependency_ready,
        dispatch_eligible=dispatch_eligible,
        parked_reason=parked_reason,
        priority=priority,
        execution_node=execution_node,
    )


def _graph(
    nodes: tuple[WorkNode, ...],
    *,
    running: tuple[str, ...] = (),
    eligible: tuple[str, ...] | None = None,
    ready: tuple[str, ...] | None = None,
    blocked: dict[str, str] | None = None,
    cycles: tuple[tuple[str, ...], ...] = (),
    unresolved: tuple[tuple[str, str], ...] = (),
    unknown: tuple[str, ...] = (),
    as_of: str = "2026-09-07T12:00:00+00:00",
    project_key: str = "demo",
    occupied_execution_slots: tuple[str, ...] = (),
    execution_slot_limit: int = MAX_DEVELOPMENT_ISSUE_LANES,
    active_worker_count: int | None = None,
) -> WorkGraph:
    if eligible is None:
        eligible = tuple(
            sorted(node.node_id for node in nodes if node.dispatch_eligible)
        )
    if ready is None:
        ready = tuple(sorted(set(eligible) | set(running)))
    if active_worker_count is None:
        # INFRA-359: a test that only ever set ``occupied_execution_slots``
        # (one worker attributed per issue) gets the same worker count
        # it would have gotten before ``active_worker_count`` existed.
        active_worker_count = len(occupied_execution_slots)
    return WorkGraph(
        project_key=project_key,
        as_of=as_of,
        nodes=nodes,
        edges=(),
        ready=ready,
        running=running,
        eligible=eligible,
        blocked=blocked or {},
        cycles=cycles,
        unresolved=unresolved,
        unknown=unknown,
        occupied_execution_slots=occupied_execution_slots,
        active_worker_count=active_worker_count,
        execution_slot_limit=execution_slot_limit,
    )


def test_disjoint_claims_are_all_selected_in_priority_order() -> None:
    nodes = (
        _node("packet:b", "packet", claims=("src/b.py",), priority=2),
        _node("packet:a", "packet", claims=("src/a.py",), priority=1),
        _node("issue:INFRA-1", "issue", claims=(), priority=1),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph)

    # Packets before issues; within packets, lower priority number first.
    assert selection.selected == ("packet:a", "packet:b", "issue:INFRA-1")
    assert selection.skipped == {}
    assert selection.wait_reason is None
    assert selection.as_of == graph.as_of


def test_shared_claim_is_never_selected_twice() -> None:
    nodes = (
        _node("packet:a", "packet", claims=("src/shared.py",), priority=1),
        _node("packet:b", "packet", claims=("src/shared.py",), priority=2),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:a",)
    assert selection.skipped == {"packet:b": "claim conflict with selected packet:a"}


def test_worktree_claim_conflict_is_also_caught() -> None:
    nodes = (
        _node("packet:a", "packet", claims=("worktree:/tmp/lane",), priority=1),
        _node("packet:b", "packet", claims=("worktree:/tmp/lane",), priority=2),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:a",)
    assert selection.skipped["packet:b"] == "claim conflict with selected packet:a"


def test_same_issue_nodes_sharing_a_worktree_claim_select_only_one() -> None:
    """INFRA-371 follow-up correction: two nodes of the SAME issue, both
    independently eligible (neither running -- ``build_graph`` only
    excludes a conflict with something currently RUNNING, never with
    another merely-eligible node), sharing one EXCLUSIVE worktree claim
    must not both be dispatched in one pass -- that would launch two
    writers onto one physical checkout concurrently. There is no
    same-issue-parent-child exemption for an exclusive claim any more
    (the prior ``_same_issue_parent_child`` filter is removed)."""

    nodes = (
        _node(
            "packet:same-issue-a",
            "packet",
            issue_id="INFRA-9001",
            claims=("worktree:/tmp/same-issue-lane",),
            priority=1,
        ),
        _node(
            "issue:INFRA-9001",
            "issue",
            issue_id="INFRA-9001",
            claims=("worktree:/tmp/same-issue-lane",),
            priority=2,
        ),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:same-issue-a",)
    assert selection.skipped == {
        "issue:INFRA-9001": "claim conflict with selected packet:same-issue-a"
    }


def test_same_issue_nodes_sharing_only_file_scope_are_both_selected() -> None:
    """The intended, disjoint parent/child delegation shape: ``file:``
    scope stays shareable through the same centralized classification
    (:func:`~hermes_orchestrator.project_work_graph.exclusive_claims`),
    so two same-issue nodes naming only a shared file are both
    selected in one pass."""

    nodes = (
        _node(
            "packet:same-issue-file-a",
            "packet",
            issue_id="INFRA-9002",
            claims=("file:shared.py",),
            priority=1,
        ),
        _node(
            "issue:INFRA-9002",
            "issue",
            issue_id="INFRA-9002",
            claims=("file:shared.py",),
            priority=2,
        ),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph)

    assert set(selection.selected) == {
        "packet:same-issue-file-a",
        "issue:INFRA-9002",
    }
    assert selection.skipped == {}


def test_packet_slot_cap_is_the_remaining_child_capacity() -> None:
    running = tuple(f"packet:running-{i}" for i in range(5))
    running_nodes = tuple(
        _node(node_id, "packet", claims=(f"src/r{i}.py",), dispatch_eligible=False)
        for i, node_id in enumerate(running)
    )
    eligible_nodes = (
        _node("packet:a", "packet", claims=("src/a.py",), priority=1),
        _node("packet:b", "packet", claims=("src/b.py",), priority=2),
    )
    # INFRA-359: the five running packets ARE five active workers; the
    # graph carries that count and the default limit is six, so exactly
    # one more launch is paced into this pass.
    graph = _graph(
        running_nodes + eligible_nodes, running=running, active_worker_count=5
    )

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:a",)
    assert selection.skipped == {"packet:b": "no slot"}


def test_packet_pacing_uses_the_narrowed_limit_minus_active_workers() -> None:
    """INFRA-359 (pre-submission critique finding 2): packet picks are
    bounded by ``execution_slot_limit - active_worker_count``, never by
    the unnarrowed contract bound minus running packet nodes. With a
    configured limit of two and one worker active, three non-conflicting
    eligible packets yield exactly ONE selection; the other two wait for
    the next pass rather than claiming ownership for launches the atomic
    reservation would refuse."""

    eligible_nodes = (
        _node("packet:0", "packet", claims=("src/p0.py",), priority=1),
        _node("packet:1", "packet", claims=("src/p1.py",), priority=2),
        _node("packet:2", "packet", claims=("src/p2.py",), priority=3),
    )
    graph = _graph(eligible_nodes, execution_slot_limit=2, active_worker_count=1)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:0",)
    assert selection.skipped == {"packet:1": "no slot", "packet:2": "no slot"}

    saturated = _graph(eligible_nodes, execution_slot_limit=2, active_worker_count=2)
    assert select_dispatch(saturated).selected == ()


def test_issue_lane_headroom_caps_issue_selection() -> None:
    """INFRA-358: issue headroom comes from ``occupied_execution_slots``.

    ``build_graph`` carries the ONE canonical Builder
    execution-occupancy set on the snapshot; ``select_dispatch`` used to
    count ``running`` issue NODES instead, which is the lifecycle count
    that reported 6/6 for a project with one attempt executing.
    """

    running = tuple(f"issue:RUN-{i}" for i in range(6))
    running_nodes = tuple(
        _node(node_id, "issue", dispatch_eligible=False) for node_id in running
    )
    eligible_nodes = (_node("issue:INFRA-1", "issue", priority=1),)
    graph = _graph(
        running_nodes + eligible_nodes,
        running=running,
        occupied_execution_slots=tuple(f"RUN-{i}" for i in range(6)),
    )

    selection = select_dispatch(graph)

    assert selection.selected == ()
    assert selection.skipped == {"issue:INFRA-1": "no slot"}
    assert selection.wait_reason is not None


def test_running_issue_nodes_alone_no_longer_consume_issue_slots() -> None:
    """The PR2 shape in miniature: six issue nodes report "running"
    while only one holds a Builder execution slot, so the eligible
    disjoint issue is still selected."""

    running = tuple(f"issue:RUN-{i}" for i in range(6))
    running_nodes = tuple(
        _node(node_id, "issue", dispatch_eligible=False) for node_id in running
    )
    eligible_nodes = (_node("issue:INFRA-1", "issue", priority=1),)
    graph = _graph(
        running_nodes + eligible_nodes,
        running=running,
        occupied_execution_slots=("RUN-0",),
    )

    selection = select_dispatch(graph)

    assert selection.selected == ("issue:INFRA-1",)
    assert selection.skipped == {}


def test_packet_and_issue_picks_share_one_worker_headroom_budget() -> None:
    """INFRA-359 correction d1dc74cc (P6): before this fix,
    ``select_dispatch`` budgeted packet picks and issue picks
    independently, each against the full ``limit - active_workers``
    headroom. With ``limit=2``, zero active workers, two disjoint
    packet nodes and two disjoint issue nodes, that let the production
    selector choose all four -- double-spending the one worker budget
    the atomic reservation/dispatch re-proofs actually enforce. Packets
    sort before issues (``_KIND_RANK``), so under the ONE shared budget
    exactly the two packets are selected in priority order and both
    issues wait for the next pass."""

    nodes = (
        _node("packet:a", "packet", claims=("src/a.py",), priority=1),
        _node("packet:b", "packet", claims=("src/b.py",), priority=2),
        _node("issue:INFRA-1", "issue", claims=(), priority=1),
        _node("issue:INFRA-2", "issue", claims=(), priority=2),
    )
    graph = _graph(nodes, execution_slot_limit=2, active_worker_count=0)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:a", "packet:b")
    assert selection.skipped == {
        "issue:INFRA-1": "no slot",
        "issue:INFRA-2": "no slot",
    }


def test_bound_roadmap_pick_draws_from_the_same_worker_headroom() -> None:
    """A bound roadmap alias's ``execution_node`` already resolves to
    its issue's own node id (``issue:<id>``), so it is counted under
    the shared "issue" worker-headroom budget exactly like a freshly
    dispatched issue -- proving the P6 fix covers all three
    worker-producing kinds, not just packet vs. issue."""

    nodes = (
        _node("packet:a", "packet", claims=("src/a.py",), priority=1),
        _node(
            "roadmap:bound-alias",
            "roadmap",
            claims=(),
            priority=1,
            issue_id="INFRA-2",
            execution_node="issue:INFRA-2",
        ),
    )
    graph = _graph(nodes, execution_slot_limit=1, active_worker_count=0)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:a",)
    assert selection.skipped == {"roadmap:bound-alias": "no slot"}


def test_max_new_caps_the_dispatch_batch() -> None:
    nodes = (
        _node("packet:a", "packet", claims=("src/a.py",), priority=1),
        _node("packet:b", "packet", claims=("src/b.py",), priority=2),
        _node("packet:c", "packet", claims=("src/c.py",), priority=3),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph, max_new=2)

    assert selection.selected == ("packet:a", "packet:b")
    assert selection.skipped == {"packet:c": "no slot"}


def test_wait_reason_none_ready_at_all() -> None:
    graph = _graph((), eligible=(), ready=())

    selection = select_dispatch(graph)

    assert selection.selected == ()
    assert "no dependency-ready work" in selection.wait_reason


def test_wait_reason_summarizes_ready_but_ineligible_reasons() -> None:
    node = _node(
        "packet:a",
        "packet",
        claims=("src/a.py",),
        dispatch_eligible=False,
        parked_reason="file conflict with running packet abc123",
    )
    graph = _graph((node,), eligible=(), ready=("packet:a",))

    selection = select_dispatch(graph)

    assert selection.selected == ()
    assert "file conflict with running packet abc123" in selection.wait_reason


def test_wait_reason_when_only_running_work_is_ready() -> None:
    node = _node(
        "packet:a",
        "packet",
        claims=("src/a.py",),
        dispatch_eligible=False,
        parked_reason=None,
        state="running",
    )
    graph = _graph((node,), running=("packet:a",), eligible=(), ready=("packet:a",))

    selection = select_dispatch(graph)

    assert selection.selected == ()
    assert selection.wait_reason is not None
    assert "running" in selection.wait_reason


def test_wait_reason_includes_cycle_and_unresolved_counts() -> None:
    graph = _graph(
        (),
        eligible=(),
        ready=(),
        cycles=(("roadmap:a", "roadmap:b"),),
        unresolved=(("roadmap:c", "roadmap:ghost"),),
    )

    selection = select_dispatch(graph)

    assert "1 cycle(s)" in selection.wait_reason
    assert "1 unresolved prerequisite(s)" in selection.wait_reason


def test_priority_none_sorts_after_any_derivable_priority() -> None:
    nodes = (
        _node("packet:no-priority", "packet", claims=("src/x.py",), priority=None),
        _node("packet:has-priority", "packet", claims=("src/y.py",), priority=5),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:has-priority", "packet:no-priority")


def test_unified_claim_vocabulary_resolves_packet_vs_bound_roadmap_overlap(
    tmp_path: Path,
) -> None:
    """File overlap does not serialize independent issue worktrees."""

    database = Database.open(tmp_path / "state.db")
    try:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "overlap-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/shared.py"],
        )

        seed_issue(database, "INFRA-2", state="queued")
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: _NOW)
        store.upsert_node(
            node_id="roadmap:overlap-alias",
            project_key=PROJECT,
            title="overlap alias",
            issue_id="INFRA-2",
            claims=("file:src/shared.py",),
        )
        bind_node(
            database,
            node_id="roadmap:overlap-alias",
            execution_node=issue_node_id("INFRA-2"),
            completion={"kind": "manual"},
            expected_revision=0,
            now=_NOW,
        )

        graph, selection = graph_snapshot(
            database,
            PROJECT,
            now=_NOW,
            slot_limit=MAX_DEVELOPMENT_ISSUE_LANES,
        )

        assert packet_node_id("overlap-packet") in graph.eligible
        assert "roadmap:overlap-alias" in graph.eligible
        assert set(selection.selected) == {
            packet_node_id("overlap-packet"), "roadmap:overlap-alias",
        }
    finally:
        database.close()


def test_graph_snapshot_builds_once_and_selects(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    try:
        seed_issue(database, "INFRA-1", state="in_development")
        seed_packet(
            database,
            "free-packet",
            issue_id="INFRA-1",
            state="planned",
            allowed_files=["src/free.py"],
        )

        graph, selection = graph_snapshot(
            database,
            PROJECT,
            now=datetime(2026, 9, 7, 12, 0, tzinfo=UTC),
            slot_limit=MAX_DEVELOPMENT_ISSUE_LANES,
        )

        assert graph.as_of == selection.as_of
        assert selection.selected == (packet_node_id("free-packet"),)
        assert isinstance(selection, DispatchSelection)
    finally:
        database.close()


# ---------------------------------------------------------------------------
# INFRA-253 production-shaped proof: this project's own approved
# remaining work (operator packet e492f634 -- INFRA-253), seeded with the
# real issue/packet/roadmap identities, proving dependency-ready differs
# from dispatch-eligible, that dispatch selection and the durable graph
# survive a restart, and that the dashboard collector's fact and
# graph_snapshot agree because they are the same call.
# ---------------------------------------------------------------------------

_INFRA_215_PACKET = "ac87d11dd2744815b54a97c70e6c6f8b"
_INFRA_215_DEP_A = "8fb7985cac83427c89e49dd66ddfa5a9"
_INFRA_215_DEP_B = "ae53bb88a7614a209ea031f20d588c10"
_INFRA_253_PACKET = "e492f634f37f45579f185aecfb0b126c"
_NOW = datetime(2026, 9, 7, 12, 0, 0, tzinfo=UTC)


def _seed_production_graph(database: Database) -> None:
    seed_issue(database, "INFRA-215", state="in_development")
    seed_issue(database, "INFRA-253", state="in_development")

    seed_packet(
        database,
        _INFRA_215_DEP_A,
        issue_id="INFRA-215",
        state="accepted",
        allowed_files=["docs/dep-a.py"],
    )
    seed_packet(
        database,
        _INFRA_215_DEP_B,
        issue_id="INFRA-215",
        state="accepted",
        allowed_files=["docs/dep-b.py"],
    )
    seed_packet(
        database,
        _INFRA_215_PACKET,
        issue_id="INFRA-215",
        state="reserved",
        allowed_files=["runtime.py", "cli.py", "merge_flow.py"],
        depends_on=[_INFRA_215_DEP_A, _INFRA_215_DEP_B],
    )
    seed_packet(
        database,
        _INFRA_253_PACKET,
        issue_id="INFRA-253",
        state="reserved",
        allowed_files=[
            "project_work_graph.py",
            "scheduler.py",
            "dashboard_sources.py",
            "dashboard_render.py",
        ],
    )
    # Overlapping claim: dependency-ready (no prerequisites of its own)
    # but conflicts with the running ac87 packet on cli.py.
    seed_packet(
        database,
        "conflict-packet",
        issue_id="INFRA-215",
        state="planned",
        allowed_files=["cli.py"],
    )
    # Independent, disjoint-file planned work: dependency-ready AND
    # dispatch-eligible alongside the two running packets.
    seed_packet(
        database,
        "independent-packet",
        issue_id="INFRA-253",
        state="planned",
        allowed_files=["src/independent_slice.py"],
    )

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: _NOW)
    store.upsert_node(
        node_id=roadmap_node_id("slice-a-canary"),
        project_key=PROJECT,
        title="Slice A canary",
    )
    store.upsert_edge(
        from_node=packet_node_id(_INFRA_215_PACKET),
        to_node=roadmap_node_id("slice-a-canary"),
        project_key=PROJECT,
    )
    store.upsert_node(
        node_id=roadmap_node_id("slice-b-pr2-trials"),
        project_key=PROJECT,
        title="Slice B PR2 trials",
        state="blocked",
        parked_reason="external event: PR2 lead candidate boundary",
    )
    store.upsert_node(
        node_id=roadmap_node_id("roadmap-node-population"),
        project_key=PROJECT,
        title="Roadmap node population",
    )
    store.upsert_edge(
        from_node=packet_node_id(_INFRA_253_PACKET),
        to_node=roadmap_node_id("roadmap-node-population"),
        project_key=PROJECT,
    )
    store.upsert_node(
        node_id=roadmap_node_id("optional-attribution-readout"),
        project_key=PROJECT,
        title="Optional attribution readout",
        optional=True,
    )


def test_production_shaped_project_work_graph_and_dispatch(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    try:
        _seed_production_graph(database)

        graph = build_graph(database, PROJECT, now=_NOW, slot_limit=6)
        nodes_by_id = {node.node_id: node for node in graph.nodes}

        ac87_id = packet_node_id(_INFRA_215_PACKET)
        e492_id = packet_node_id(_INFRA_253_PACKET)
        conflict_id = packet_node_id("conflict-packet")
        independent_id = packet_node_id("independent-packet")
        slice_a = roadmap_node_id("slice-a-canary")
        slice_b = roadmap_node_id("slice-b-pr2-trials")
        node_population = roadmap_node_id("roadmap-node-population")
        optional_readout = roadmap_node_id("optional-attribution-readout")

        # The two real work packets are running.
        assert ac87_id in graph.running
        assert e492_id in graph.running

        # Dependency-ready differs from dispatch-eligible: conflict-packet
        # has no unresolved prerequisite of its own (dependency-ready) but
        # collides with the running ac87 packet on cli.py.
        assert conflict_id in graph.ready
        assert conflict_id in graph.eligible
        assert nodes_by_id[conflict_id].parked_reason is None

        # An independent, disjoint-file planned packet is selected while
        # the two real packets keep running.
        assert independent_id in graph.eligible
        selection = select_dispatch(graph)
        assert set(selection.selected) == {independent_id, conflict_id}
        assert selection.wait_reason is None

        # Both roadmap prerequisite edges are still open -- neither
        # downstream roadmap node is ready yet.
        assert nodes_by_id[slice_a].dependency_ready is False
        assert nodes_by_id[slice_a].parked_reason == f"waiting on {ac87_id}"
        assert nodes_by_id[node_population].dependency_ready is False
        assert nodes_by_id[node_population].parked_reason == f"waiting on {e492_id}"

        # The externally-parked roadmap node carries its concrete reason.
        assert nodes_by_id[slice_b].state == "blocked"
        assert nodes_by_id[slice_b].parked_reason == (
            "blocked: external event: PR2 lead candidate boundary"
        )

        # An optional roadmap node is dependency-ready but never becomes
        # an authorized/eligible node.
        assert nodes_by_id[optional_readout].dependency_ready is True
        assert optional_readout not in graph.eligible
        assert nodes_by_id[optional_readout].parked_reason == (
            "not authorized (optional)"
        )

        # Accepting the ac87 packet releases its downstream roadmap node.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET state = 'accepted' "
                "WHERE packet_id = ?",
                (_INFRA_215_PACKET,),
            )
        graph_after_accept = build_graph(database, PROJECT, now=_NOW, slot_limit=6)
        nodes_after_accept = {
            node.node_id: node for node in graph_after_accept.nodes
        }
        assert nodes_after_accept[slice_a].dependency_ready is True
        assert slice_a not in graph_after_accept.eligible
        assert nodes_after_accept[slice_a].parked_reason == "missing execution binding"
        # roadmap-node-population still waits on the still-running e492.
        assert nodes_after_accept[node_population].dependency_ready is False

        # A cycle and an unresolved prerequisite, added to this same
        # graph, fail closed: neither becomes ready/eligible.
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: _NOW)
        cycle_a = roadmap_node_id("cycle-a")
        cycle_b = roadmap_node_id("cycle-b")
        store.upsert_node(node_id=cycle_a, project_key=PROJECT, title="Cycle A")
        store.upsert_node(node_id=cycle_b, project_key=PROJECT, title="Cycle B")
        store.upsert_edge(from_node=cycle_a, to_node=cycle_b, project_key=PROJECT)
        store.upsert_edge(from_node=cycle_b, to_node=cycle_a, project_key=PROJECT)
        dangling = roadmap_node_id("dangling-work")
        store.upsert_node(node_id=dangling, project_key=PROJECT, title="Dangling")
        store.upsert_edge(
            from_node=roadmap_node_id("nonexistent-prereq"),
            to_node=dangling,
            project_key=PROJECT,
        )

        graph_with_defects = build_graph(database, PROJECT, now=_NOW, slot_limit=6)
        assert graph_with_defects.cycles == ((cycle_a, cycle_b),)
        assert (dangling, roadmap_node_id("nonexistent-prereq")) in (
            graph_with_defects.unresolved
        )
        for defect_id in (cycle_a, cycle_b, dangling):
            assert defect_id not in graph_with_defects.ready
            assert defect_id not in graph_with_defects.eligible

        # graph_snapshot and the dashboard collector's fact agree because
        # the fact is built from exactly this call.
        graph_direct, selection_direct = graph_snapshot(
            database,
            PROJECT,
            now=_NOW,
            slot_limit=MAX_DEVELOPMENT_ISSUE_LANES,
        )
        assert graph_direct.as_dict() == graph_with_defects.as_dict()
        fact = _work_graph_fact_or_missing(
            database,
            PROJECT,
            now=_NOW,
            slot_limits=None,
        )
        assert fact is not None
        assert fact.as_of == graph_direct.as_of
        assert fact.selected == selection_direct.selected
        assert fact.wait_reason == selection_direct.wait_reason
        assert fact.eligible_count == len(graph_direct.eligible)
        assert fact.running_count == len(graph_direct.running)
        assert fact.cycles_count == len(graph_direct.cycles)
        assert fact.unresolved_count == len(graph_direct.unresolved)
    finally:
        database.close()

    # Restart consistency: reopening the database yields identical
    # ready/running/blocked/eligible sets and the identical selection.
    reopened = Database.open(db_path)
    try:
        graph_reopened, selection_reopened = graph_snapshot(
            reopened,
            PROJECT,
            now=_NOW,
            slot_limit=MAX_DEVELOPMENT_ISSUE_LANES,
        )
    finally:
        reopened.close()

    assert graph_reopened.ready == graph_with_defects.ready
    assert graph_reopened.running == graph_with_defects.running
    assert graph_reopened.blocked == graph_with_defects.blocked
    assert graph_reopened.eligible == graph_with_defects.eligible
    assert selection_reopened.selected == selection_direct.selected
    assert selection_reopened.wait_reason == selection_direct.wait_reason


def test_unprovable_worktree_identity_is_skipped_typed_and_never_selected() -> None:
    """INFRA-371 correction db630835: a node whose exclusive claim is a
    ``wt:legacy:`` identity can be proven neither free nor conflicting
    -- ``select_dispatch`` skips it with the typed
    ``worktree_identity_unprovable`` reason (never selects it, never
    reports a claim conflict), while typed ``wt:git:`` identities
    conflict by exact membership exactly as before."""

    nodes = (
        _node("packet:a", "packet", claims=("wt:legacy:packet-a",), priority=1),
        _node(
            "packet:b", "packet", claims=("wt:git:0123456789abcdef/lane",), priority=2
        ),
        _node(
            "packet:c", "packet", claims=("wt:git:0123456789abcdef/lane",), priority=3
        ),
    )
    graph = _graph(nodes)

    selection = select_dispatch(graph)

    assert selection.selected == ("packet:b",)
    assert selection.skipped == {
        "packet:a": "worktree_identity_unprovable",
        "packet:c": "claim conflict with selected packet:b",
    }


# -- INFRA-410: the durable pause row, not a double, holds the planner ----


def test_the_durable_pause_row_holds_the_dispatch_planner_and_the_graph(
    database: Database, queue_service: QueueService
) -> None:
    """The planner already refuses a paused project (INFRA-234) -- this
    asserts it does so from the DURABLE ``project_pauses`` row, through
    the exact wiring ``runtime.py`` composes
    (``paused_projects=ProjectPauses.paused_projects``), and that the
    graph the same tick reads now AGREES instead of advertising the
    held work as dispatchable.
    """

    from hermes_orchestrator.project_pauses import ProjectPauses

    admit(queue_service, "ENG-7", "demo", 1)
    admit(queue_service, "ENG-8", "other", 1)
    pauses = ProjectPauses(database, events=EventStore(database))
    scheduler = Scheduler(
        queue_service,
        mode="observe",
        paused_projects=pauses.paused_projects,
        database=database,
    )

    pause = pauses.pause("demo", reason="wind-down", actor="operator:jesse")

    actions = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))
    assert not any(action.project_key == "demo" for action in actions)
    assert [
        (action.project_key, action.issue_id)
        for action in actions
        if action.kind == "start_project_cell"
    ] == [("other", "ENG-8")]

    # The same durable row, read by the graph at its own cut.
    graph, selection = graph_snapshot(
        database, "demo", now=datetime.now(UTC), slot_limit=6
    )
    assert graph.pause == pause
    assert selection.selected == ()
    assert selection.wait_reason == pause.describe()

    # Cleared by the SAME command: the planner and the graph both
    # return to ordinary operation.
    pauses.resume("demo", actor="operator:jesse")

    resumed = scheduler.plan(FakeSnapshot(pressure="green", can_admit=True))
    assert any(action.project_key == "demo" for action in resumed)
    resumed_graph, _ = graph_snapshot(
        database, "demo", now=datetime.now(UTC), slot_limit=6
    )
    assert resumed_graph.pause is None


# ---------------------------------------------------------------------------
# INFRA-601: correction packets take a fair share, never every free slot
# ---------------------------------------------------------------------------


def _rework(correction: str, *, priority: int = 1) -> WorkNode:
    return _node(
        f"packet:rework:{correction}",
        "packet",
        claims=(f"wt:lane-{correction}",),
        priority=priority,
        issue_id=f"INFRA-{correction}",
    )


def _lane(issue: str, *, priority: int = 2) -> WorkNode:
    return _node(f"issue:{issue}", "issue", claims=(), priority=priority)


def test_corrections_take_at_most_half_the_free_slots_while_lanes_wait() -> None:
    """PR2: six slots, two active, five correction packets and three ready
    lanes. Packets sort before issues, so before INFRA-601 the five
    corrections took all four free slots. Now they take ceil(4/2) = 2 and
    the lanes get the rest; the deferred corrections carry the typed
    share skip."""

    from hermes_orchestrator.scheduler import CORRECTION_SHARE_SKIP

    nodes = (
        *(_rework(f"c{index}") for index in range(1, 6)),
        *(_lane(f"INFRA-60{index}") for index in range(1, 4)),
    )
    graph = _graph(nodes, execution_slot_limit=6, active_worker_count=2)

    selection = select_dispatch(graph)

    assert selection.selected == (
        "packet:rework:c1",
        "packet:rework:c2",
        "issue:INFRA-601",
        "issue:INFRA-602",
    )
    # The text is formatted at skip time: the share is spent (0 left) and
    # two slots were still free for the lanes when c3..c5 were skipped.
    for index in (3, 4, 5):
        assert selection.skipped[f"packet:rework:c{index}"] == (
            f"{CORRECTION_SHARE_SKIP}: correction packets may take 2 of 4 free "
            "worker slots while other ready work waits (0 of that share left, "
            "2 slots free)"
        )
    assert selection.skipped["issue:INFRA-603"] == "no slot"


def test_with_only_corrections_eligible_every_free_slot_is_usable() -> None:
    """Work-conserving: no other worker-producing node is eligible, so the
    share does not apply."""

    nodes = tuple(_rework(f"c{index}") for index in range(1, 6))
    graph = _graph(nodes, execution_slot_limit=6, active_worker_count=2)

    selection = select_dispatch(graph)

    assert selection.selected == tuple(
        f"packet:rework:c{index}" for index in range(1, 5)
    )
    assert selection.skipped == {"packet:rework:c5": "no slot"}


def test_a_slot_the_lanes_cannot_use_goes_back_to_a_deferred_correction() -> None:
    """Work-conserving re-pass: one lane conflicts with a selected node's
    claim, so its slot returns to the first deferred correction."""

    nodes = (
        *(_rework(f"c{index}") for index in range(1, 5)),
        _node("issue:INFRA-611", "issue", claims=("wt:shared",), priority=2),
        _node("issue:INFRA-612", "issue", claims=("wt:shared",), priority=3),
    )
    graph = _graph(nodes, execution_slot_limit=6, active_worker_count=2)

    selection = select_dispatch(graph)

    assert selection.selected == (
        "packet:rework:c1",
        "packet:rework:c2",
        "issue:INFRA-611",
        "packet:rework:c3",
    )
    assert selection.skipped["issue:INFRA-612"].startswith("claim conflict")
    assert selection.skipped["packet:rework:c4"] == "no slot"


def test_running_corrections_count_against_the_pool_share() -> None:
    """ceil(6/2) = 3 of the pool: with three corrections already running
    the lane is served first, and the correction only gets the slot the
    lane left free (work-conserving)."""

    running = tuple(
        _node(
            f"packet:rework:r{index}",
            "packet",
            state="running",
            dispatch_eligible=False,
            issue_id=f"INFRA-r{index}",
        )
        for index in range(1, 4)
    )
    nodes = (*running, _rework("c1"), _lane("INFRA-621"))
    graph = _graph(
        nodes,
        running=tuple(node.node_id for node in running),
        execution_slot_limit=6,
        active_worker_count=3,
    )

    selection = select_dispatch(graph)

    assert selection.selected == ("issue:INFRA-621", "packet:rework:c1")


def test_slot_holders_names_nothing_taken_when_every_eligible_node_skipped() -> None:
    """INFRA-601 correction 62e69fab packet 4: ``slot_holders`` has one
    free-slot line. With every eligible worker node skipped (an
    unprovable worktree identity) the free slots are selected for
    nothing, and the shortfall still names the counts it read."""

    from hermes_orchestrator.scheduler import slot_holders, worker_shortfall

    nodes = (
        _node(
            "packet:legacy-6013",
            "packet",
            claims=("wt:legacy:packet-6013",),
            priority=1,
            issue_id="INFRA-6013",
        ),
    )
    graph = _graph(nodes, execution_slot_limit=3, active_worker_count=1)
    selection = select_dispatch(graph)
    assert selection.selected == ()

    line = slot_holders(graph, selection)

    assert line == (
        "the 2 free of 3 worker slots (1 active): "
        "none selected: every eligible node was skipped"
    )
    shortfall = worker_shortfall(graph, selection)
    assert shortfall is not None
    assert line in shortfall.detail
    assert dict(shortfall.waiting) == {
        "packet:legacy-6013": "worktree_identity_unprovable"
    }
