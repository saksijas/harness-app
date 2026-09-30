"""INFRA-336 independent-review Findings 2 and 5 regression coverage.

Finding 2: a bound roadmap alias's combined resource claims must be held
against every OTHER node for its executor issue's WHOLE occupying
lifetime (``in_development`` OR ``review``), not only while the executor
is literally "running" -- otherwise a second roadmap node (or a roadmap
node bound to a different queued issue) can be selected on the very same
resource the first executor is still holding.

Finding 5: an issue parked in ``review`` occupies the project's
development lane exactly like ``in_development`` does
(``cells._OCCUPYING_ISSUE_STATES`` / ``cells.development_lane_saturated``).
The graph must reuse that ONE canonical predicate rather than a
graph-local re-implementation that only knew about literal "running", and
a review-state issue node must report ``state == "review"`` (parked "in
review"), never "unknown".
"""

from __future__ import annotations

import json

import pytest

from hermes_orchestrator.cells import (
    MAX_DEVELOPMENT_ISSUE_LANES,
    development_lane_saturated,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    build_graph,
    issue_node_id,
)
from hermes_orchestrator.scheduler import select_dispatch
from tests.test_project_work_graph import NOW, PROJECT, seed_issue

RESOURCE = "resource:pr2-builder-postgres"


@pytest.fixture
def database(tmp_path):
    # Mirrors the ``database`` fixture in tests/test_project_work_graph.py
    # and tests/test_graph_lifecycle.py -- a real, on-disk schema per test
    # rather than a shared/mocked connection.
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _bind_alias(
    database: Database,
    *,
    node: str,
    issue: str,
    claims: tuple[str, ...] = (RESOURCE,),
) -> WorkGraphStore:
    """Create a roadmap node linked to ``issue`` and bind it as that
    issue's execution, the same two-step primitive every other binding
    test in this suite (``tests/test_graph_lifecycle.py``) uses."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=node,
        project_key=PROJECT,
        title=node,
        issue_id=issue,
        claims=claims,
    )
    bind_node(
        database,
        node_id=node,
        execution_node=f"issue:{issue}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    return store


def _unbound_roadmap_claim(
    database: Database, *, node: str, claims: tuple[str, ...] = (RESOURCE,)
) -> None:
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id=node, project_key=PROJECT, title=node, claims=claims)


def _open_builder_claim(database: Database, issue_id: str) -> None:
    """Open a development work claim -- claim RETENTION only.

    INFRA-359: this is deliberately NOT a worker slot -- see
    :func:`_open_builder_worker` for that. A development claim without
    a live execution or reservation now consumes zero worker capacity;
    it still holds the issue's files/worktree against a conflicting
    claim (Finding 2), which is what every test in
    ``TestBoundClaimHeldForExecutorLifetime`` actually exercises.
    """

    from hermes_orchestrator.work_claims import WorkClaims

    WorkClaims(database, events=EventStore(database)).open(
        project_key=PROJECT,
        issue_id=issue_id,
        cell_id=f"cell-{issue_id}",
        role="development",
    )


#: One project has exactly ONE active development cell at a time
#: (``one_active_cell_per_project_lane``) -- several concurrent
#: workers on one project are several live CHILD executions within
#: that one session, never several cells. ``_open_builder_worker``
#: shares this cell/session across every call in a test.
_WORKER_CELL_ID = "cell-shared"
_WORKER_SESSION_ID = "session-shared"


def _open_builder_worker(database: Database, issue_id: str) -> None:
    """Durably occupy ONE Builder worker slot for ``issue_id``
    (INFRA-359): the project's single shared ACTIVE ``project_cells``
    row (created on first use), a live ``lead_children`` execution for
    its session, AND the development work claim.

    Attribution caveat: when more than one issue's claim is open on
    this shared cell, ``execution_occupancy.active_workers`` cannot
    attribute any one live execution to a single issue (more than one
    open development claim is, by design, "not determinable") -- tests
    using several calls assert on ``active_worker_count`` (the total),
    never on ``occupied_execution_slots`` membership.
    """

    from hermes_orchestrator.work_claims import WorkClaims

    existing = database.execute(
        "SELECT 1 FROM project_cells WHERE cell_id = ?", (_WORKER_CELL_ID,)
    ).fetchone()
    with database.transaction() as connection:
        if existing is None:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "session_id, created_at, updated_at) VALUES "
                "(?, ?, 'active', ?, ?, ?)",
                (
                    _WORKER_CELL_ID,
                    PROJECT,
                    _WORKER_SESSION_ID,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, ?, 1, 'started', ?, NULL, NULL)",
            (_WORKER_SESSION_ID, f"child-{issue_id}", NOW.isoformat()),
        )
    WorkClaims(database, events=EventStore(database)).open(
        project_key=PROJECT,
        issue_id=issue_id,
        cell_id=_WORKER_CELL_ID,
        role="development",
    )


class TestBoundClaimHeldForExecutorLifetime:
    """Finding 2."""

    @pytest.mark.parametrize("executor_state", ["in_development", "review"])
    @pytest.mark.parametrize("second_is_bound", [False, True])
    def test_second_node_conflicts_while_executor_occupies(
        self, database: Database, executor_state: str, second_is_bound: bool
    ) -> None:
        seed_issue(database, "EXEC-1", state=executor_state)
        _bind_alias(database, node="roadmap:alias", issue="EXEC-1")

        if second_is_bound:
            seed_issue(database, "OTHER-1", state="queued")
            _bind_alias(database, node="roadmap:other", issue="OTHER-1")
        else:
            _unbound_roadmap_claim(database, node="roadmap:other")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        nodes_by_id = {n.node_id: n for n in graph.nodes}
        other = nodes_by_id["roadmap:other"]

        assert other.dispatch_eligible is False
        assert other.parked_reason is not None
        assert "conflict" in other.parked_reason
        assert RESOURCE in other.parked_reason
        assert issue_node_id("EXEC-1") in other.parked_reason
        assert "roadmap:other" not in graph.eligible

        selection = select_dispatch(graph)
        assert "roadmap:other" not in selection.selected

    def test_executor_own_claim_carries_the_combined_resource(
        self, database: Database
    ) -> None:
        # Sanity check on the mechanism itself: the executor issue node's
        # OWN claims (not just the alias's) must carry the resource, since
        # that is what every other node's conflict check consults.
        seed_issue(database, "EXEC-2", state="in_development")
        _bind_alias(database, node="roadmap:alias2", issue="EXEC-2")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        executor = next(n for n in graph.nodes if n.node_id == issue_node_id("EXEC-2"))
        assert RESOURCE in executor.claims


class TestClaimReleasedOnCompletion:
    """Finding 2, item 3."""

    def test_claim_is_released_once_executor_is_done(self, database: Database) -> None:
        # An UNBOUND roadmap node is never truly dispatch_eligible by
        # design (the binding section always forces it False with
        # "missing execution binding" once nothing else -- e.g. a claim
        # conflict -- already explains its parked_reason), so "released
        # -> becomes eligible" can only be observed on a second node that
        # CAN become eligible: one bound to a different, otherwise-ready
        # queued issue.
        seed_issue(database, "EXEC-3", state="in_development")
        _bind_alias(database, node="roadmap:alias3", issue="EXEC-3")
        seed_issue(database, "OTHER-3", state="queued")
        _bind_alias(database, node="roadmap:other3", issue="OTHER-3")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        other = next(n for n in graph.nodes if n.node_id == "roadmap:other3")
        assert other.dispatch_eligible is False
        assert other.parked_reason is not None
        assert "conflict" in other.parked_reason

        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state='done' WHERE issue_id='EXEC-3'"
            )

        graph_after = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        other_after = next(
            n for n in graph_after.nodes if n.node_id == "roadmap:other3"
        )
        assert other_after.dispatch_eligible is True
        assert other_after.parked_reason is None
        assert "roadmap:other3" in graph_after.eligible

        selection = select_dispatch(graph_after)
        assert "roadmap:other3" in selection.selected


class TestAliasNeverConflictsWithOwnExecutor:
    """Finding 2, item 4."""

    @pytest.mark.parametrize(
        ("executor_state", "expected_reason"),
        [("in_development", "execution is running"), ("review", "in review")],
    )
    def test_alias_reason_names_execution_state_never_a_conflict(
        self, database: Database, executor_state: str, expected_reason: str
    ) -> None:
        seed_issue(database, "EXEC-4", state=executor_state)
        _bind_alias(database, node="roadmap:alias4", issue="EXEC-4")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        alias = next(n for n in graph.nodes if n.node_id == "roadmap:alias4")

        assert alias.dispatch_eligible is False
        assert alias.parked_reason == expected_reason
        assert "conflict" not in (alias.parked_reason or "")


class TestCapacityAgreesWithCanonicalPredicate:
    """Finding 5, re-pointed first by INFRA-358 then by INFRA-359.

    INFRA-359 (operator clarification 2026-09-16): issue dispatch no
    longer holds or checks a worker slot AT ALL -- a lane saturated by
    lifecycle claims (or even by admitted issue COUNT) never parks a
    queued issue's own eligibility any more. What real worker
    saturation still bounds is PACING: ``select_dispatch`` picks no new
    issue in one pass once every worker slot is genuinely occupied
    (live executions, not lifecycle claims), while the node itself
    stays eligible and is picked up the moment a worker frees one.
    """

    def _seed_saturated_lane(self, database: Database) -> None:
        for index in range(MAX_DEVELOPMENT_ISSUE_LANES):
            issue_id = f"DEV-{index}"
            seed_issue(database, issue_id, state="in_development")
            _open_builder_claim(database, issue_id)
        seed_issue(database, "REVIEWING-1", state="review")
        seed_issue(database, "QUEUED-1", state="queued")

    def test_occupied_lane_by_claims_alone_never_parks_the_queued_issue(
        self, database: Database
    ) -> None:
        """Six lifecycle claims with NO live worker: the queued issue
        is fully eligible and selected -- claim retention alone never
        held a worker slot under INFRA-359."""

        self._seed_saturated_lane(database)

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        queued = next(n for n in graph.nodes if n.node_id == issue_node_id("QUEUED-1"))
        assert queued.dispatch_eligible is True
        assert queued.parked_reason is None
        assert (
            development_lane_saturated(
                database, project_key=PROJECT, issue_id="QUEUED-1"
            , limit=MAX_DEVELOPMENT_ISSUE_LANES)
            is False
        )

        selection = select_dispatch(graph)
        assert selection.selected == ("issue:QUEUED-1",)

    def test_real_worker_saturation_paces_selection_not_eligibility(
        self, database: Database
    ) -> None:
        """Six GENUINE live workers: the queued issue is STILL
        eligible (no per-issue refusal), but ``select_dispatch`` picks
        nothing this pass -- pacing, not a parked reason."""

        for index in range(MAX_DEVELOPMENT_ISSUE_LANES):
            issue_id = f"DEV-{index}"
            seed_issue(database, issue_id, state="in_development")
            _open_builder_worker(database, issue_id)
        seed_issue(database, "QUEUED-1", state="queued")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        assert graph.active_worker_count == MAX_DEVELOPMENT_ISSUE_LANES
        queued = next(n for n in graph.nodes if n.node_id == issue_node_id("QUEUED-1"))
        assert queued.dispatch_eligible is True
        assert queued.parked_reason is None
        assert (
            development_lane_saturated(
                database, project_key=PROJECT, issue_id="QUEUED-1"
            , limit=MAX_DEVELOPMENT_ISSUE_LANES)
            is True
        )

        selection = select_dispatch(graph)
        assert selection.selected == ()
        assert selection.skipped.get("issue:QUEUED-1") == "no slot"

    def test_one_fewer_occupying_issue_both_agree_eligible(
        self, database: Database
    ) -> None:
        for index in range(MAX_DEVELOPMENT_ISSUE_LANES):
            issue_id = f"DEV-{index}"
            seed_issue(database, issue_id, state="in_development")
            _open_builder_worker(database, issue_id)
        seed_issue(database, "QUEUED-1", state="queued")
        # Terminal settlement releases DEV-0's slot: the ``done``
        # transition is exactly where production closes its claim and
        # settles the child execution.
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state='done' WHERE issue_id='DEV-0'"
            )
            connection.execute(
                "UPDATE work_claims SET state='closed', closed_at=?, "
                "closed_reason='issue.completed' WHERE issue_id='DEV-0'",
                (NOW.isoformat(),),
            )
            connection.execute(
                "UPDATE lead_children SET state='completed', completed_at=? "
                "WHERE child_id='child-DEV-0'",
                (NOW.isoformat(),),
            )

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        assert graph.active_worker_count == MAX_DEVELOPMENT_ISSUE_LANES - 1
        queued = next(n for n in graph.nodes if n.node_id == issue_node_id("QUEUED-1"))
        assert queued.dispatch_eligible is True
        assert queued.parked_reason is None
        assert (
            development_lane_saturated(
                database, project_key=PROJECT, issue_id="QUEUED-1"
            , limit=MAX_DEVELOPMENT_ISSUE_LANES)
            is False
        )

        selection = select_dispatch(graph)
        assert selection.selected == ("issue:QUEUED-1",)


class TestReviewOccupiesClaimsButNotExecution:
    """INFRA-358: the two axes are deliberately different widths.

    A reviewed issue keeps every resource claim it committed (Finding 2
    above is unchanged) while consuming no Builder execution slot, so a
    disjoint ready task refills behind it.
    """

    def test_reviewed_issue_holds_its_claims_and_frees_its_slot(
        self, database: Database
    ) -> None:
        seed_issue(database, "EXEC-R", state="review")
        _open_builder_claim(database, "EXEC-R")
        _bind_alias(database, node="roadmap:aliasR", issue="EXEC-R")

        # Claim retention: a second node wanting the same resource is
        # still parked on the conflict, exactly as before.
        _unbound_roadmap_claim(database, node="roadmap:otherR")
        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        other = next(n for n in graph.nodes if n.node_id == "roadmap:otherR")
        assert other.dispatch_eligible is False
        assert RESOURCE in (other.parked_reason or "")

        # Execution occupancy: the reviewed issue consumes no slot.
        assert graph.occupied_execution_slots == ()
        assert (
            development_lane_saturated(
                database, project_key=PROJECT, issue_id="QUEUED-X"
            , limit=MAX_DEVELOPMENT_ISSUE_LANES)
            is False
        )

    def test_a_returned_correction_never_creates_or_frees_a_worker_slot(
        self, database: Database
    ) -> None:
        """INFRA-359: an unresolved returned correction consumes ZERO
        worker slots by contract -- unlike the INFRA-358 predicate this
        replaces, it neither reacquires a slot for the corrected issue
        nor changes any OTHER issue's dispatch eligibility."""

        for index in range(MAX_DEVELOPMENT_ISSUE_LANES - 1):
            seed_issue(database, f"DEV-{index}", state="in_development")
            _open_builder_worker(database, f"DEV-{index}")
        seed_issue(database, "EXEC-R", state="review")
        _open_builder_claim(database, "EXEC-R")
        seed_issue(database, "QUEUED-1", state="queued")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        assert graph.active_worker_count == MAX_DEVELOPMENT_ISSUE_LANES - 1
        queued = next(
            n for n in graph.nodes if n.node_id == issue_node_id("QUEUED-1")
        )
        assert queued.dispatch_eligible is True

        database.execute(
            "INSERT INTO lead_corrections("
            "correction_id, project_key, issue_id, source, repository, "
            "branch, pr_number, reviewed_sha, packets_json, state, "
            "created_at) VALUES ('corr-R', ?, 'EXEC-R', 'codex_review', "
            "'owner/demo', 'feature/exec-r', 12, ?, '[]', 'pending', ?)",
            (PROJECT, "a" * 40, NOW.isoformat()),
        )

        after = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        assert after.active_worker_count == MAX_DEVELOPMENT_ISSUE_LANES - 1
        parked = next(
            n for n in after.nodes if n.node_id == issue_node_id("QUEUED-1")
        )
        assert parked.dispatch_eligible is True
        assert parked.parked_reason is None


class TestReviewStateIssueNodeIsKnown:
    """Finding 5, item 6."""

    def test_review_issue_is_review_not_unknown(self, database: Database) -> None:
        seed_issue(database, "REV-1", state="review")

        graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == issue_node_id("REV-1"))

        assert node.state == "review"
        assert node.parked_reason == "in review"
        assert issue_node_id("REV-1") not in graph.unknown


# --- Sol correction on 86fdbd2: committed claims survive scope changes -------


def _held_against_other(database: Database, *, other_issue: str, claim: str):
    """Bind a second roadmap node (on ``other_issue``, queued) that wants
    ``claim`` and return its graph node -- parked with a conflict while
    the first execution holds the claim, eligible once it is released."""

    seed_issue(database, other_issue, state="queued")
    _bind_alias(database, node="roadmap:second", issue=other_issue, claims=(claim,))
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    return graph, next(n for n in graph.nodes if n.node_id == "roadmap:second")


class TestCommittedClaimsSurviveScopeChanges:
    """Refreshing a bound running/review issue's roadmap claims from A to
    B used to free A and let a second issue take it while the first
    execution still occupied its lane."""

    @pytest.mark.parametrize("state", ["in_development", "review"])
    def test_scope_mutation_keeps_the_committed_claim_held(
        self, database: Database, state: str
    ) -> None:
        seed_issue(database, "EXEC-1", state=state)
        store = _bind_alias(database, node="roadmap:first", issue="EXEC-1")
        # Scope drift: the node's claims move from A to B behind the
        # binding's back (an edit through the supported upsert).
        store.upsert_node(
            node_id="roadmap:first",
            project_key=PROJECT,
            title="roadmap:first",
            issue_id="EXEC-1",
            claims=("resource:other",),
        )
        graph, second = _held_against_other(
            database, other_issue="EXEC-2", claim=RESOURCE
        )
        assert second.dispatch_eligible is False
        assert RESOURCE in (second.parked_reason or "")
        assert "roadmap:second" not in select_dispatch(graph).selected
        # The executor still carries the committed claim A as well as B.
        executor = next(n for n in graph.nodes if n.node_id == issue_node_id("EXEC-1"))
        assert RESOURCE in executor.claims and "resource:other" in executor.claims
        # The stale-scope reason stays visible on the alias itself.
        first = next(n for n in graph.nodes if n.node_id == "roadmap:first")
        assert first.dispatch_eligible is False
        assert "scope changed" in (first.parked_reason or "")

    def test_active_renewal_unions_rather_than_drops_claims(
        self, database: Database
    ) -> None:
        seed_issue(database, "EXEC-1", state="in_development")
        store = _bind_alias(database, node="roadmap:first", issue="EXEC-1")
        store.upsert_node(
            node_id="roadmap:first",
            project_key=PROJECT,
            title="roadmap:first",
            issue_id="EXEC-1",
            claims=("resource:other",),
        )
        renewed = bind_node(
            database,
            node_id="roadmap:first",
            execution_node="issue:EXEC-1",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
        assert renewed["revision"] == 2
        assert sorted(json.loads(renewed["claims_json"])) == sorted(
            [RESOURCE, "resource:other"]
        )
        graph, second = _held_against_other(
            database, other_issue="EXEC-2", claim=RESOURCE
        )
        assert second.dispatch_eligible is False
        assert RESOURCE in (second.parked_reason or "")
        # Renewal cleared the stale-scope reason: the alias is now
        # parked only on its executor's state, never on a conflict.
        first = next(n for n in graph.nodes if n.node_id == "roadmap:first")
        assert "scope changed" not in (first.parked_reason or "")
        assert "conflict" not in (first.parked_reason or "")

    def test_committed_claim_is_released_once_execution_completes(
        self, database: Database
    ) -> None:
        seed_issue(database, "EXEC-1", state="in_development")
        store = _bind_alias(database, node="roadmap:first", issue="EXEC-1")
        store.upsert_node(
            node_id="roadmap:first",
            project_key=PROJECT,
            title="roadmap:first",
            issue_id="EXEC-1",
            claims=("resource:other",),
        )
        database.execute(
            "UPDATE admitted_issues SET state='done' WHERE issue_id='EXEC-1'"
        )
        graph, second = _held_against_other(
            database, other_issue="EXEC-2", claim=RESOURCE
        )
        assert second.dispatch_eligible is True
        assert "roadmap:second" in select_dispatch(graph).selected
        # A renewal after completion snapshots only the current claims.
        renewed = bind_node(
            database,
            node_id="roadmap:first",
            execution_node="issue:EXEC-1",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
        assert json.loads(renewed["claims_json"]) == ["resource:other"]
