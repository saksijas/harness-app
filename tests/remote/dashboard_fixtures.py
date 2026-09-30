"""Code-generated sample dashboard snapshots -- TEST DATA ONLY.

These are the INFRA-351 design fixtures. INFRA-357 moved them out of the
product console behind a ``/dashboard/mockup`` route; INFRA-560 retired
that route (and its ``dashboard_mockup`` flag) and moved the builders here,
so no sample data ships in the package. The browser rendering tests serve
a fixture to the real ``/dashboard`` page by intercepting its
``/dashboard/snapshot.json`` poll, exercising ``console.js`` against every
graph shape through the same fetch path the live page uses.

Each snapshot mirrors the live projection contract field for field
(``remote/views.py`` ``ProjectionSnapshotView`` plus the dashboard's
per-task ``evidence``/``history`` arrays), built fresh per call.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

_FIXTURE_GENERATED_AT = "2026-09-16T00:00:00+00:00"


def _fx_evidence(
    kind: str, ref: str, label: str, *, at: str | None = None
) -> dict[str, Any]:
    """One bounded evidence/history entry. ``at`` is an optional timestamp;
    unknown is ``None``, never invented."""

    return {"kind": kind, "ref": ref, "label": label, "at": at}


def _fx_task(
    task_id: str,
    title: str,
    *,
    state: str = "ready",
    kind: str = "task",
    parent_task_id: str | None = None,
    prerequisites: tuple[str, ...] = (),
    aliases: tuple[str, ...] = (),
    dependency_ready: bool = True,
    dispatch_eligible: bool = True,
    readiness_reason: str | None = None,
    authorized: bool = True,
    optional: bool = False,
    owner_role: str | None = None,
    owner_session: str | None = None,
    claims: tuple[str, ...] = (),
    claims_available: bool = True,
    priority: int | None = None,
    issue_id: str | None = None,
    linear_issue_id: str | None = None,
    linear_url: str | None = None,
    evidence: tuple[dict[str, Any], ...] = (),
    evidence_available: bool = True,
    history: tuple[dict[str, Any], ...] = (),
    history_available: bool = True,
    completed_at: str | None = None,
    cancellation: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "aliases": list(aliases),
        "issue_id": issue_id,
        "title": title,
        "kind": kind,
        "state": state,
        "parent_task_id": parent_task_id,
        "prerequisites": list(prerequisites),
        "dependency_ready": dependency_ready,
        "dispatch_eligible": dispatch_eligible,
        "readiness_reason": readiness_reason,
        "authorized": authorized,
        "optional": optional,
        "owner_role": owner_role,
        "owner_session": owner_session,
        # ``claims_available`` names the scope source itself as unavailable
        # (INFRA-351 correction 5b9dc9eb packet P3) -- distinct from a
        # confirmed-empty ``claims`` list, which stays "None" below,
        # exactly like ``evidence_available``/``history_available``
        # already distinguish "confirmed empty" from "source unavailable"
        # for those two fields. Defaults to ``True`` (claims supplied);
        # INFRA-350/357 mirror this field exactly, never inferring it from
        # list emptiness.
        "claims": list(claims),
        "claims_available": claims_available,
        "priority": priority,
        "linear_issue_id": linear_issue_id,
        "linear_url": linear_url,
        # Bounded evidence/history arrays (INFRA-351 correction packet P3):
        # each entry is {kind, ref, label, at?}. An empty tuple plus
        # ``*_available=True`` is an honest "nothing recorded" state; an
        # ``*_available=False`` fixture names the source as unavailable
        # rather than guessing -- INFRA-350/357 mirror both fields exactly.
        "evidence": list(evidence),
        "evidence_available": evidence_available,
        "history": list(history),
        "history_available": history_available,
        # INFRA-565: the projection's completion time (merge/settlement),
        # set only on a ``done`` task.
        "completed_at": completed_at,
        # INFRA-609: why/when a cancelled task was cancelled and what
        # replaced it; ``None`` for live work.
        "cancellation": cancellation,
    }


def _fx_edge(
    from_task_id: str, to_task_id: str, *, kind: str = "prerequisite"
) -> dict[str, Any]:
    return {"from_task_id": from_task_id, "to_task_id": to_task_id, "kind": kind}


def _fx_worker(
    session_id: str,
    cell_id: str,
    *,
    live_executions: int = 1,
    reserved_packets: int = 0,
    workers: int = 1,
    issue_ids: tuple[str, ...] = (),
) -> dict[str, Any]:
    return {
        "session_id": session_id,
        "cell_id": cell_id,
        "live_executions": live_executions,
        "reserved_packets": reserved_packets,
        "workers": workers,
        "issue_ids": list(issue_ids),
    }


def _fx_project(
    project_key: str,
    *,
    milestones: tuple[str, ...] = (),
    milestones_available: bool = True,
    worker_count: int = 0,
    worker_limit: int | None = None,
    graph_wait_reason: str | None = None,
    selected_task_ids: tuple[str, ...] = (),
    unavailable: tuple[str, ...] = (),
    workers: tuple[dict[str, Any], ...] = (),
    edges: tuple[dict[str, Any], ...] = (),
    tasks: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    return {
        "project_key": project_key,
        "milestones": list(milestones),
        "milestones_available": milestones_available,
        "worker_count": worker_count,
        "worker_limit": worker_limit,
        "graph_as_of": _FIXTURE_GENERATED_AT,
        "graph_wait_reason": graph_wait_reason,
        "selected_task_ids": list(selected_task_ids),
        "unavailable": list(unavailable),
        "workers": list(workers),
        "edges": list(edges),
        "tasks": list(tasks),
    }


def _fx_snapshot(
    *,
    revision: int = 1,
    truncated: bool = False,
    stale: bool = False,
    unavailable: tuple[str, ...] = (),
    projects: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    return {
        "revision": revision,
        "generated_at": _FIXTURE_GENERATED_AT,
        "truncated": truncated,
        "stale": stale,
        "unavailable": list(unavailable),
        "projects": list(projects),
    }


def _build_empty_fixture() -> dict[str, Any]:
    return _fx_snapshot(
        projects=(
            _fx_project(
                "empty-demo",
                worker_count=0,
                worker_limit=2,
                unavailable=("milestones",),
                milestones_available=False,
            ),
        ),
    )


def _build_single_fixture() -> dict[str, Any]:
    task = _fx_task(
        "task-solo",
        "Ship the console shell",
        state="ready",
        aliases=("SOLO-1",),
        priority=2,
        issue_id="issue-solo",
        linear_issue_id="INFRA-900",
        linear_url="https://linear.app/jo-solutions/issue/INFRA-900",
        claims=("source",),
    )
    return _fx_snapshot(
        projects=(
            _fx_project(
                "single-demo",
                milestones=("Milestone 1",),
                worker_count=1,
                worker_limit=1,
                tasks=(task,),
                workers=(
                    _fx_worker("session-1", "cell-1", issue_ids=("issue-solo",)),
                ),
            ),
        ),
    )


def _build_branching_fixture() -> dict[str, Any]:
    tasks = (
        _fx_task(
            "task-a",
            "Design schema",
            state="done",
            aliases=("BR-1",),
            owner_role="builder",
            owner_session="session-a",
            claims=("source", "tests"),
        ),
        _fx_task(
            "task-b",
            "Build API",
            state="running",
            prerequisites=("task-a",),
            owner_role="builder",
            owner_session="session-b",
            claims=("source", "tests"),
            evidence=(
                _fx_evidence(
                    "commit",
                    "abc123f",
                    "Initial API commit",
                    at="2026-09-15T10:00:00+00:00",
                ),
                _fx_evidence(
                    "pull_request",
                    "#42",
                    "Build API pull request",
                    at="2026-09-15T12:00:00+00:00",
                ),
            ),
            history=(
                _fx_evidence(
                    "event",
                    "dispatch-1",
                    "Dispatched to session-b",
                    at="2026-09-15T09:00:00+00:00",
                ),
                _fx_evidence(
                    "event",
                    "claim-1",
                    "Claimed source, tests",
                    at="2026-09-15T09:05:00+00:00",
                ),
            ),
        ),
        _fx_task(
            "task-c",
            "Build UI",
            state="blocked",
            prerequisites=("task-a",),
            dependency_ready=False,
            dispatch_eligible=False,
            readiness_reason="waiting on worker capacity",
            evidence=(),
            evidence_available=False,
            history=(),
            history_available=False,
        ),
        _fx_task(
            "task-d",
            "Integrate",
            # A deliberately out-of-vocabulary state (INFRA-350's projection
            # is one of console.js's ``WORK_NODE_STATES``): exercises the defensive
            # ``unknown`` display fallback for corrupt/unrecognized data,
            # never a guess.
            state="archived",
            prerequisites=("task-b", "task-c"),
            dependency_ready=False,
            dispatch_eligible=False,
            readiness_reason="upstream tasks not complete",
        ),
    )
    edges = (
        _fx_edge("task-a", "task-b"),
        _fx_edge("task-a", "task-c"),
        _fx_edge("task-b", "task-d"),
        _fx_edge("task-c", "task-d"),
    )
    return _fx_snapshot(
        projects=(
            _fx_project(
                "branching-demo",
                milestones=("Milestone 1",),
                worker_count=2,
                worker_limit=3,
                tasks=tasks,
                edges=edges,
                workers=(
                    _fx_worker(
                        "session-a", "cell-1", issue_ids=("task-a", "task-b")
                    ),
                    _fx_worker("session-b", "cell-2", live_executions=0),
                ),
            ),
        ),
    )


def _build_disconnected_fixture() -> dict[str, Any]:
    tasks = (
        _fx_task("comp1-a", "Component 1 root", state="done"),
        _fx_task(
            "comp1-b",
            "Component 1 child",
            state="ready",
            prerequisites=("comp1-a",),
        ),
        _fx_task(
            "comp2-a",
            "Component 2 root",
            state="blocked",
            dependency_ready=False,
            dispatch_eligible=False,
            readiness_reason="waiting on external service",
        ),
        _fx_task("isolated", "Isolated task", state="archived"),
    )
    edges = (_fx_edge("comp1-a", "comp1-b"),)
    return _fx_snapshot(
        projects=(
            _fx_project(
                "disconnected-demo",
                worker_count=1,
                worker_limit=2,
                graph_wait_reason="graph projection paused pending refresh",
                tasks=tasks,
                edges=edges,
            ),
        ),
    )


def _build_nested_fixture() -> dict[str, Any]:
    tasks = (
        _fx_task(
            "milestone-1", "Milestone: Launch", state="running", kind="milestone"
        ),
        _fx_task(
            "sub-1",
            "Subtask: wiring",
            state="done",
            kind="subtask",
            parent_task_id="milestone-1",
        ),
        _fx_task(
            "sub-2",
            "Subtask: tests",
            # Prerequisites met (the projection's "ready"), held back by
            # worker capacity: displays as Waiting.
            state="ready",
            kind="subtask",
            parent_task_id="milestone-1",
            prerequisites=("sub-1",),
            dispatch_eligible=False,
            readiness_reason="waiting on worker capacity",
        ),
        _fx_task(
            "sub-2-1",
            "Nested detail",
            state="blocked",
            kind="subtask",
            parent_task_id="sub-2",
            prerequisites=("sub-2",),
            dependency_ready=False,
            dispatch_eligible=False,
            readiness_reason="waiting on sub-2",
        ),
    )
    edges = (_fx_edge("sub-1", "sub-2"), _fx_edge("sub-2", "sub-2-1"))
    return _fx_snapshot(
        projects=(
            _fx_project(
                "nested-demo",
                milestones=("Launch",),
                worker_count=1,
                worker_limit=2,
                tasks=tasks,
                edges=edges,
            ),
        ),
    )


# Deterministic, code-generated -- never a static blob -- so the fixture
# exercises real layered-layout and grouping behavior at a size a fixed
# literal could not honestly represent.
_LARGE_GROUP_COUNT = 10
_LARGE_TASKS_PER_GROUP = 10

# Valid work-node (``state``, ``dependency_ready``, ``dispatch_eligible``)
# combinations, one per console.js ``displayState`` bucket (``ready``, ``waiting``,
# the two ways to land on ``blocked``, ``running``, ``review``, ``done``) -- cycled
# across the generated tasks so this fixture exercises every display state
# at scale, never an invented vocabulary value.
_LARGE_STATE_CYCLE: tuple[tuple[str, bool, bool], ...] = (
    ("ready", True, True),
    ("ready", True, False),
    ("planned", False, False),
    ("blocked", False, False),
    ("running", True, False),
    ("review", True, False),
    ("done", True, False),
)


def _build_large_fixture() -> dict[str, Any]:
    tasks: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    for group in range(_LARGE_GROUP_COUNT):
        parent_id = f"group-{group}-root"
        root_state, root_dependency_ready, root_dispatch_eligible = (
            _LARGE_STATE_CYCLE[group % len(_LARGE_STATE_CYCLE)]
        )
        tasks.append(
            _fx_task(
                parent_id,
                f"Milestone {group}",
                state=root_state,
                kind="milestone",
                dependency_ready=root_dependency_ready,
                dispatch_eligible=root_dispatch_eligible,
                readiness_reason=(
                    "waiting on worker capacity"
                    if root_state == "ready" and not root_dispatch_eligible
                    else None
                ),
            )
        )
        previous_child: str | None = None
        for index in range(_LARGE_TASKS_PER_GROUP - 1):
            child_id = f"group-{group}-task-{index}"
            state, dependency_ready, dispatch_eligible = _LARGE_STATE_CYCLE[
                (group + index + 1) % len(_LARGE_STATE_CYCLE)
            ]
            prerequisites = (previous_child,) if previous_child else ()
            blocked_on_dependency = state == "blocked" or (
                state == "planned" and not dependency_ready
            )
            tasks.append(
                _fx_task(
                    child_id,
                    f"Group {group} task {index}",
                    state=state,
                    kind="task",
                    parent_task_id=parent_id,
                    prerequisites=prerequisites,
                    dependency_ready=dependency_ready,
                    dispatch_eligible=dispatch_eligible,
                    readiness_reason=(
                        f"waiting on {previous_child or parent_id}"
                        if blocked_on_dependency
                        else (
                            "waiting on worker capacity"
                            if state == "ready"
                            and dependency_ready
                            and not dispatch_eligible
                            else None
                        )
                    ),
                )
            )
            for prerequisite_id in prerequisites:
                edges.append(_fx_edge(prerequisite_id, child_id))
            previous_child = child_id
    assert len(tasks) == _LARGE_GROUP_COUNT * _LARGE_TASKS_PER_GROUP
    return _fx_snapshot(
        truncated=True,
        projects=(
            _fx_project(
                "large-demo",
                milestones=tuple(
                    f"Milestone {group}" for group in range(_LARGE_GROUP_COUNT)
                ),
                worker_count=4,
                worker_limit=6,
                tasks=tuple(tasks),
                edges=tuple(edges),
                workers=(
                    _fx_worker(
                        "session-large",
                        "cell-large",
                        live_executions=4,
                        reserved_packets=2,
                        workers=4,
                    ),
                ),
            ),
        ),
    )


def _build_states_matrix_fixture() -> dict[str, Any]:
    """One task per display-state bucket (INFRA-351 slice C2), including
    the defensive ``unknown`` fallback for a state outside the work-node
    vocabulary -- exercises every console.js ``displayState`` branch directly.

    Production-shaped: a planned node whose prerequisites are done is the
    projection's ``ready`` (``project_work_graph.build_graph``), so only a
    dependency-blocked node stays ``planned``."""

    tasks = (
        _fx_task(
            "state-ready",
            "Ready task",
            state="ready",
            dispatch_eligible=True,
            dependency_ready=True,
        ),
        _fx_task(
            "state-waiting",
            "Waiting task",
            state="planned",
            dispatch_eligible=False,
            dependency_ready=True,
            readiness_reason="waiting on worker capacity",
        ),
        _fx_task(
            "state-planned-blocked",
            "Blocked-by-dependency task",
            state="planned",
            dispatch_eligible=False,
            dependency_ready=False,
            readiness_reason="upstream tasks not complete",
        ),
        _fx_task(
            "state-blocked",
            "Explicitly blocked task",
            state="blocked",
            dispatch_eligible=False,
            dependency_ready=False,
            readiness_reason="blocked upstream",
        ),
        _fx_task("state-running", "Running task", state="running"),
        _fx_task(
            "state-review",
            "In-review task",
            state="review",
            dispatch_eligible=False,
            readiness_reason="in review",
        ),
        _fx_task("state-done", "Done task", state="done"),
        # INFRA-609: a packet the graph projects as cancelled with no
        # roadmap record (its issue is done) -- the projection's fallback
        # cancellation (remote/views.py): obsolete, not recorded, its own
        # parked reason as the note, no date.
        _fx_task(
            "state-cancelled",
            "Cancelled task",
            state="cancelled",
            kind="packet",
            dispatch_eligible=False,
            readiness_reason="obsolete: issue STATES-9 is done",
            cancellation={
                "reason": "obsolete",
                "reason_recorded": False,
                "replaced_by": None,
                "cancelled_at": None,
                "note": "obsolete: issue STATES-9 is done",
            },
        ),
        _fx_task("state-unknown", "Corrupt-state task", state="archived"),
    )
    return _fx_snapshot(
        projects=(
            _fx_project(
                "states-demo",
                worker_count=0,
                worker_limit=1,
                tasks=tasks,
            ),
        ),
    )


def _build_multi_fixture() -> dict[str, Any]:
    """Two independent projects (INFRA-351 correction packet P2/P4): proves
    project-level filtering and per-graph accessible regions against more
    than the single project every other fixture carries."""

    alpha_tasks = (
        _fx_task("alpha-a", "Alpha root", state="done", claims=("source",)),
        _fx_task(
            "alpha-b",
            "Alpha next",
            state="ready",
            prerequisites=("alpha-a",),
        ),
    )
    beta_tasks = (
        _fx_task("beta-a", "Beta root", state="running"),
        _fx_task(
            "beta-b",
            "Beta next",
            state="blocked",
            prerequisites=("beta-a",),
            dependency_ready=False,
            dispatch_eligible=False,
            readiness_reason="waiting on beta-a",
        ),
    )
    return _fx_snapshot(
        projects=(
            _fx_project(
                "alpha-demo",
                milestones=("Alpha milestone",),
                worker_count=1,
                worker_limit=2,
                tasks=alpha_tasks,
                edges=(_fx_edge("alpha-a", "alpha-b"),),
                workers=(_fx_worker("session-alpha", "cell-alpha"),),
            ),
            _fx_project(
                "beta-demo",
                milestones=("Beta milestone",),
                worker_count=0,
                worker_limit=1,
                tasks=beta_tasks,
                edges=(_fx_edge("beta-a", "beta-b"),),
            ),
        ),
    )


# --- INFRA-565: a project at the agent-orchestration graph's scale ---------
#
# About 400 tasks, like the live agent-orchestration graph the operator
# looked at: most are done (each with a real, distinct completion time
# spread over thirty days, chained by prerequisites, some edgeless), a
# frontier of unfinished work waiting on each other and on done work, a
# Ready pool of not-started tasks with no unfinished prerequisite, two
# cancelled tasks and one done task with no recorded completion time.

_SCALE_PROJECT = "agent-orchestration-demo"
_SCALE_DONE = 360
_SCALE_START = datetime(2026, 8, 20, 9, 0, tzinfo=UTC)
#: Every done task finishes this long after the previous one (360 tasks
#: over about thirty days).
_SCALE_STEP = timedelta(minutes=117)

#: The frontier: (suffix, state, dependency_ready, prerequisites). Done
#: prerequisites are named by index into the done range.
_SCALE_FRONTIER: tuple[tuple[str, str, bool, tuple[str, ...]], ...] = (
    ("run-1", "running", True, ("d:350", "d:351")),
    ("run-2", "running", True, ("d:340",)),
    ("run-3", "running", True, ("d:355",)),
    ("run-4", "running", True, ()),
    ("rev-1", "review", True, ("d:356", "d:357")),
    ("rev-2", "review", True, ("d:330",)),
    ("rev-3", "review", True, ("d:345",)),
    ("blk-1", "blocked", False, ("d:320",)),
    # INFRA-565: blk-2's ONLY prerequisite is cancelled, never done -- it
    # must render as blk-2's own visible blocker, not fold into a done chip.
    ("blk-2", "blocked", False, ("cancelled-1",)),
    ("wait-1", "planned", False, ("run-1",)),
    ("wait-2", "planned", False, ("run-1", "d:352")),
    ("wait-3", "planned", False, ("run-2",)),
    ("wait-4", "planned", False, ("rev-1",)),
    ("wait-5", "planned", False, ("rev-2", "run-3")),
    # wait-6 also waits on d:320 -- blk-1's OWN done prerequisite, in a
    # different, disconnected cluster. INFRA-565: a done prerequisite
    # shared by two clusters is counted once in total, not once per
    # referencing cluster.
    ("wait-6", "planned", False, ("rev-3", "d:320")),
    ("wait-7", "planned", False, ("blk-1",)),
    ("wait-8", "planned", False, ("run-4", "d:300")),
    ("wait-9", "planned", False, ("wait-1",)),
    ("wait-10", "planned", False, ("wait-2", "wait-3")),
    ("wait-11", "planned", False, ("wait-4",)),
    ("wait-12", "planned", False, ("wait-10",)),
    ("wait-13", "planned", False, ("pool-1",)),
)
_SCALE_POOL = 16


def scale_completed_at(index: int) -> str:
    """The completion time of the ``index``-th done task."""

    return (_SCALE_START + _SCALE_STEP * index).isoformat()


def scale_done_id(index: int) -> str:
    return f"issue:AOX-{100 + index}"


def _scale_prerequisites(index: int) -> tuple[str, ...]:
    """Done task ``index``'s prerequisites: short chains, some fan-in, and
    every eleventh task edgeless (no prerequisite and never one)."""

    if index % 11 == 0 or index % 6 == 1:
        return ()
    picks = []
    for back in (1, 3) if index % 4 == 0 else (1,):
        candidate = index - back
        while candidate > 0 and candidate % 11 == 0:
            candidate -= 1
        if candidate > 0:
            picks.append(scale_done_id(candidate))
    return tuple(dict.fromkeys(picks))


def _build_scale_fixture() -> dict[str, Any]:
    tasks: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []

    def resolve(name: str) -> str:
        if name.startswith("d:"):
            return scale_done_id(int(name[2:]))
        return f"issue:AOX-{name.upper()}"

    def add(task: dict[str, Any]) -> None:
        tasks.append(task)
        for prerequisite in task["prerequisites"]:
            edges.append(_fx_edge(prerequisite, task["task_id"]))

    for index in range(_SCALE_DONE):
        add(
            _fx_task(
                scale_done_id(index),
                f"Delivered change {index}",
                state="done",
                issue_id=f"AOX-{100 + index}",
                prerequisites=_scale_prerequisites(index),
                dispatch_eligible=False,
                priority=index % 4 + 1,
                completed_at=scale_completed_at(index),
            )
        )
    for suffix, state, dependency_ready, prerequisites in _SCALE_FRONTIER:
        waiting = [name for name in prerequisites if not name.startswith("d:")]
        add(
            _fx_task(
                resolve(suffix),
                f"Frontier {suffix}",
                state=state,
                issue_id=f"AOX-{suffix.upper()}",
                prerequisites=tuple(resolve(name) for name in prerequisites),
                dependency_ready=dependency_ready,
                dispatch_eligible=False,
                readiness_reason=(
                    "waiting on " + ", ".join(resolve(n) for n in waiting)
                    if waiting
                    else ("blocked" if state == "blocked" else None)
                ),
                owner_role="builder" if state in ("running", "review") else None,
                priority=2 if suffix.endswith("1") else 3,
            )
        )
    for index in range(1, _SCALE_POOL + 1):
        eligible = index <= 12
        add(
            _fx_task(
                f"issue:AOX-POOL-{index}",
                f"Ready pool task {index}",
                state="ready" if eligible else "planned",
                issue_id=f"AOX-POOL-{index}",
                # Every fourth pool task waits only on done work.
                prerequisites=(
                    (scale_done_id(200 + index),) if index % 4 == 0 else ()
                ),
                dependency_ready=True,
                dispatch_eligible=eligible,
                readiness_reason=None if eligible else "waiting on worker capacity",
                priority=(index % 4) + 1,
            )
        )
    # INFRA-609: CANCELLED-1 is a duplicate of run-1 whose link to blk-2
    # was never released (an unresolved legacy link); CANCELLED-2 is
    # obsolete. Neither is ever drawn in the graph: both are listed in the
    # Cancelled section.
    scale_cancellations = {
        1: {
            "reason": "duplicate",
            "reason_recorded": True,
            "replaced_by": "issue:AOX-RUN-1",
            "cancelled_at": "2026-09-28T16:05:00+00:00",
            "note": "Duplicate of AOX-RUN-1",
        },
        2: {
            "reason": "obsolete",
            "reason_recorded": False,
            "replaced_by": None,
            "cancelled_at": "2026-09-27 08:40:00",
            "note": "dropped after the 2026-09-20 ruling",
        },
    }
    for index in (1, 2):
        add(
            _fx_task(
                f"issue:AOX-CANCELLED-{index}",
                f"Cancelled idea {index}",
                state="cancelled",
                issue_id=f"AOX-CANCELLED-{index}",
                linear_url=(
                    f"https://linear.app/jo-solutions/issue/AOX-CANCELLED-{index}"
                ),
                dispatch_eligible=False,
                cancellation=scale_cancellations[index],
            )
        )
    add(
        _fx_task(
            "packet:5f1c2a9e0b7d",
            "packet 5f1c2a9e (AOX-150)",
            state="done",
            kind="packet",
            issue_id="AOX-150",
            parent_task_id=scale_done_id(50),
            dispatch_eligible=False,
        )
    )
    return _fx_snapshot(
        projects=(
            _fx_project(
                _SCALE_PROJECT,
                worker_count=4,
                worker_limit=6,
                tasks=tuple(tasks),
                edges=tuple(edges),
            ),
        ),
    )


def _build_cross_project_scale_fixture() -> dict[str, Any]:
    """INFRA-565 packet 2(c): "cross-a" is at scale (>40 tasks, so it has
    a Ready pool); one of its frontier tasks depends on "cross-b"'s own
    not-started task and "cross-b"'s own done task. A related project's
    prerequisite may still be drawn in the graph as context, but must
    never appear in "cross-a"'s OWN Ready pool or History."""

    a_tasks: list[dict[str, Any]] = []
    a_edges: list[dict[str, Any]] = []

    def add_a(task: dict[str, Any]) -> None:
        a_tasks.append(task)
        for prerequisite in task["prerequisites"]:
            a_edges.append(_fx_edge(prerequisite, task["task_id"]))

    # Done, edgeless filler to push cross-a past FRONTIER_MIN_TASKS (40)
    # so it has a Ready pool at all.
    for index in range(44):
        add_a(
            _fx_task(
                f"issue:CROSSA-DONE-{index}",
                f"Cross A delivered {index}",
                state="done",
                issue_id=f"CROSSA-DONE-{index}",
                dispatch_eligible=False,
                completed_at=(_SCALE_START + _SCALE_STEP * index).isoformat(),
            )
        )
    add_a(
        _fx_task(
            "issue:CROSSA-POOL-1",
            "Cross A pool task",
            state="ready",
            issue_id="CROSSA-POOL-1",
            dependency_ready=True,
            dispatch_eligible=True,
        )
    )
    add_a(
        _fx_task(
            "issue:CROSSA-FRONTIER-1",
            "Cross A frontier task",
            state="blocked",
            issue_id="CROSSA-FRONTIER-1",
            prerequisites=("issue:CROSSB-NOT-STARTED", "issue:CROSSB-DONE"),
            dependency_ready=False,
            dispatch_eligible=False,
            readiness_reason="waiting on issue:CROSSB-NOT-STARTED",
        )
    )

    b_tasks = (
        # cross-b's OWN not-started, dependency-ready task -- it must
        # never land in cross-a's Ready pool under "Dispatch picks from
        # here", even though it is a prerequisite drawn in cross-a's
        # graph.
        _fx_task(
            "issue:CROSSB-NOT-STARTED",
            "Cross B not started",
            state="planned",
            issue_id="CROSSB-NOT-STARTED",
            dependency_ready=True,
            dispatch_eligible=True,
        ),
        # cross-b's OWN finished work -- it must never land in cross-a's
        # History, even though it may fold into cross-a's graph as a
        # done-chip prerequisite.
        _fx_task(
            "issue:CROSSB-DONE",
            "Cross B delivered",
            state="done",
            issue_id="CROSSB-DONE",
            dispatch_eligible=False,
            completed_at=_SCALE_START.isoformat(),
        ),
    )
    return _fx_snapshot(
        projects=(
            _fx_project(
                "cross-a",
                worker_count=1,
                worker_limit=2,
                tasks=tuple(a_tasks),
                edges=tuple(a_edges),
            ),
            _fx_project(
                "cross-b",
                worker_count=0,
                worker_limit=1,
                tasks=b_tasks,
            ),
        ),
    )


DASHBOARD_FIXTURES: dict[str, Any] = {
    "empty": _build_empty_fixture,
    "single": _build_single_fixture,
    "branching": _build_branching_fixture,
    "disconnected": _build_disconnected_fixture,
    "nested": _build_nested_fixture,
    "large": _build_large_fixture,
    "states": _build_states_matrix_fixture,
    "multi": _build_multi_fixture,
    "scale": _build_scale_fixture,
    "cross-scale": _build_cross_project_scale_fixture,
}

DEFAULT_DASHBOARD_FIXTURE = "branching"


# --- the display-state reference mapping ------------------------------------
#
# INFRA-350's projection gives each task its own work-node vocabulary in
# ``state`` -- never a display vocabulary. console.js's ``displayState`` maps
# a task's ``state`` plus its readiness flags onto the CSS class and
# aria-label word below; this is the reference the browser suite checks the
# client against (the server no longer renders tasks, so no server copy of
# the mapping exists to drift from it).

#: Every final state ``project_work_graph.build_graph`` emits.
WORK_NODE_STATES = (
    "planned",
    "ready",
    "running",
    "review",
    "blocked",
    "done",
    "cancelled",
)
DASHBOARD_TASK_STATES = (
    "ready",
    "waiting",
    "blocked",
    "running",
    "review",
    "done",
    "cancelled",
    "unknown",
)


def expected_display_state(task: dict[str, Any]) -> str:
    state = task.get("state")
    if state not in WORK_NODE_STATES:
        return "unknown"
    if state == "running":
        return "running"
    if state == "review":
        return "review"
    if state == "done":
        return "done"
    # INFRA-565: cancelled is its own bucket -- never a satisfied
    # prerequisite, so it must never collapse into "done".
    if state == "cancelled":
        return "cancelled"
    if state == "blocked":
        return "blocked"
    if state == "ready":
        return "ready"
    if task.get("dispatch_eligible"):
        return "ready"
    if task.get("dependency_ready"):
        return "waiting"
    return "blocked"


#: Every task in the "states" fixture names its own expected display bucket,
#: including the defensive ``unknown`` fallback for a ``state`` outside the
#: work-node vocabulary.
STATES_FIXTURE_EXPECTATIONS = {
    "state-ready": "ready",
    "state-waiting": "waiting",
    "state-planned-blocked": "blocked",
    "state-blocked": "blocked",
    "state-running": "running",
    "state-review": "review",
    "state-done": "done",
    "state-cancelled": "cancelled",
    "state-unknown": "unknown",
}
