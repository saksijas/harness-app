"""INFRA-540: the daemon admits dependency-ready graph steps when a
project's admitted-and-unclaimed queue falls below its low-water mark.

Every case drives the real daemon tick (``cli._run_daemon(once=True)``)
with a real ``QueueService``, ``WorkGraphStore`` and ``Database``;
the only double is the Linear read port, which maps each issue id to a
status and priority. Rows are schema-shaped with distinct issue ids and
priorities.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_auto_admit import (
    GRAPH_AUTO_ADMIT_REQUESTER,
    GraphAutoAdmit,
    configured_low_water,
)
from hermes_orchestrator.linear import LinearIssueReader, _parse_issue
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.project_work_graph import WorkGraphStore, roadmap_node_id
from hermes_orchestrator.queue import QueueService
from tests.test_project_work_graph import NOW, PROJECT
from tests.test_supervisor import FakeService


@dataclass(frozen=True)
class FakeIssue:
    issue_id: str
    status: str
    priority: int | None


class FakeLinear:
    """``graph_auto_admit.LinearBatchReads`` double: issue id ->
    (status, priority). An id it does not know is absent from the answer,
    like an issue Linear did not return; ``unreachable`` raises, like an
    outage."""

    def __init__(self, issues: dict[str, tuple[str, int | None]]) -> None:
        self.issues = issues
        self.calls: list[list[str]] = []
        self.unreachable = False
        self.on_read: Callable[[list[str]], None] | None = None

    @property
    def reads(self) -> list[str]:
        return [issue_id for call in self.calls for issue_id in call]

    def get_issues(self, issue_ids: Sequence[str]) -> dict[str, FakeIssue]:
        self.calls.append(list(issue_ids))
        if self.unreachable:
            raise ConnectionError("linear unreachable")
        if self.on_read is not None:
            self.on_read(list(issue_ids))
        return {
            issue_id: FakeIssue(issue_id, *self.issues[issue_id])
            for issue_id in issue_ids
            if issue_id in self.issues
        }


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _queue(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {PROJECT})


def _graph(database: Database) -> WorkGraphStore:
    return WorkGraphStore(database, events=EventStore(database))


def _step(
    database: Database,
    slug: str,
    issue_id: str,
    *,
    plan_priority: int | None = None,
    state: str = "planned",
    authorized: bool = True,
    after: str | None = None,
) -> str:
    node_id = roadmap_node_id(slug)
    _graph(database).upsert_node(
        node_id=node_id,
        project_key=PROJECT,
        title=f"step {slug}",
        issue_id=issue_id,
        authorized=authorized,
        state=state,
    )
    with database.transaction() as connection:
        # Distinct creation times fix the graph order; plan_priority is
        # the planning column migration 0133 added.
        connection.execute(
            "UPDATE work_nodes SET plan_priority = ?, created_at = ? WHERE node_id = ?",
            (
                plan_priority,
                f"2026-09-01T00:00:{len(_nodes(database)):02d}+00:00",
                node_id,
            ),
        )
    if after is not None:
        _graph(database).upsert_edge(
            from_node=roadmap_node_id(after), to_node=node_id, project_key=PROJECT
        )
    return node_id


def _nodes(database: Database) -> list[str]:
    return [
        str(row["node_id"])
        for row in database.execute("SELECT node_id FROM work_nodes").fetchall()
    ]


def _manual_admit(database: Database, issue_id: str, *, priority: int = 2) -> None:
    _queue(database).admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=PROJECT,
            linear_priority=priority,
            admitted_by="operator",
            instruction_id=f"manual-{issue_id}",
        )
    )


def _project(**extra: object) -> ProjectConfig:
    return ProjectConfig(
        linear_team="INFRA",
        repo_path=Path("/repo"),
        integration_branch="main",
        github_repo="owner/repo",
        **extra,
    )


def _auto_admit(
    database: Database, linear: FakeLinear, *, mark: int | None
) -> GraphAutoAdmit:
    """The production composition's low-water resolver over a project
    that sets ``auto_admit_low_water: mark`` (``None``: key absent)."""

    project = _project() if mark is None else _project(auto_admit_low_water=mark)
    settings = SimpleNamespace(projects={PROJECT: project}, roles=None)
    return GraphAutoAdmit(
        database,
        queue=_queue(database),
        work_graph=_graph(database),
        linear_reads=linear,
        low_water=lambda project_key: configured_low_water(settings, project_key),
        slot_limits=lambda _project: 6,
        operator_assignee_id=OPERATOR_ID,
    )


async def _tick(database: Database, auto_admit: GraphAutoAdmit) -> None:
    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        projects=(PROJECT,),
        graph_auto_admit=auto_admit,
    )


def _auto_admissions(database: Database) -> list[tuple[str, int, str]]:
    """``(issue_id, priority, requested_by)`` per auto admission, in the
    order ``issue.admitted`` was journaled."""

    rows = database.execute(
        "SELECT e.aggregate_id, e.payload_json, a.priority "
        "FROM events e JOIN admitted_issues a ON a.issue_id = e.aggregate_id "
        "WHERE e.event_type = 'issue.admitted' ORDER BY e.sequence"
    ).fetchall()
    result = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        if payload.get("requested_by") == GRAPH_AUTO_ADMIT_REQUESTER:
            result.append(
                (str(row["aggregate_id"]), int(row["priority"]), "graph-auto-admit")
            )
    return result


def _counts(database: Database) -> tuple[int, int, int]:
    return (
        int(database.execute("SELECT COUNT(*) FROM admitted_issues").fetchone()[0]),
        int(database.execute("SELECT COUNT(*) FROM events").fetchone()[0]),
        int(
            database.execute(
                "SELECT COUNT(*) FROM work_nodes WHERE state = 'planned'"
            ).fetchone()[0]
        ),
    )


def _node_state(database: Database, node_id: str) -> str:
    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id = ?", (node_id,)
    ).fetchone()
    return str(row["state"])


# (a) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_below_mark_admits_ready_steps_in_priority_order(
    database: Database,
) -> None:
    # Graph order a, b, c, d, e. Plan priority ranks first, then Linear
    # priority, then graph order; Linear fills in where the plan has none.
    _step(database, "a", "INFRA-9001")  # Linear 3
    _step(database, "b", "INFRA-9002", plan_priority=2)
    _step(database, "c", "INFRA-9003")  # Linear 1
    _step(database, "d", "INFRA-9004", plan_priority=1)
    _step(database, "e", "INFRA-9005")  # Linear 2
    linear = FakeLinear(
        {
            "INFRA-9001": ("Todo", 3),
            "INFRA-9002": ("Todo", 4),
            "INFRA-9003": ("Backlog", 1),
            "INFRA-9004": ("Todo", 3),
            "INFRA-9005": ("Todo", 2),
        }
    )
    # One queued, unclaimed row already counts against the mark of 5.
    _manual_admit(database, "INFRA-8001")

    await _tick(database, _auto_admit(database, linear, mark=5))

    assert _auto_admissions(database) == [
        ("INFRA-9004", 1, "graph-auto-admit"),
        ("INFRA-9002", 2, "graph-auto-admit"),
        ("INFRA-9003", 1, "graph-auto-admit"),
        ("INFRA-9005", 2, "graph-auto-admit"),
    ]
    # One batched Linear read for every candidate.
    assert len(linear.calls) == 1
    # The lowest-priority ready step waits: the mark is reached.
    assert (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id = 'INFRA-9001'"
        ).fetchone()
        is None
    )
    row = database.execute(
        "SELECT state, instruction_id FROM admitted_issues WHERE issue_id = ?",
        ("INFRA-9003",),
    ).fetchone()
    assert (row["state"], row["instruction_id"]) == (
        "queued",
        "graph-auto-admit:INFRA-9003",
    )


@pytest.mark.asyncio
async def test_claimed_queued_rows_do_not_count_toward_the_mark(
    database: Database,
) -> None:
    _manual_admit(database, "INFRA-8001")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, "
            "cell_id, role, state, opened_at, updated_at) "
            "VALUES ('claim-1', ?, 'INFRA-8001', 'cell-1', 'development', "
            "'active', ?, ?)",
            (PROJECT, NOW.isoformat(), NOW.isoformat()),
        )
    _step(database, "a", "INFRA-9011")
    linear = FakeLinear({"INFRA-9011": ("Todo", 2)})

    await _tick(database, _auto_admit(database, linear, mark=1))

    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9011"]


# (b) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_done_bound_step_is_marked_done_not_admitted(
    database: Database,
) -> None:
    done = _step(database, "done", "INFRA-9021", plan_priority=1)
    cancelled = _step(database, "gone", "INFRA-9022", plan_priority=1)
    _step(database, "open", "INFRA-9023", plan_priority=2)
    linear = FakeLinear(
        {
            "INFRA-9021": ("Done", 1),
            "INFRA-9022": ("Canceled", 1),
            "INFRA-9023": ("In Progress", 2),
        }
    )

    await _tick(database, _auto_admit(database, linear, mark=4))

    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9023"]
    assert _node_state(database, done) == "done"
    assert _node_state(database, cancelled) == "cancelled"
    for issue_id in ("INFRA-9021", "INFRA-9022"):
        assert (
            database.execute(
                "SELECT 1 FROM admitted_issues WHERE issue_id = ?", (issue_id,)
            ).fetchone()
            is None
        )
    event = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'work_graph.node_state' AND aggregate_id = ?",
        (done,),
    ).fetchone()
    assert json.loads(event["payload_json"])["state"] == "done"


# (c) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_blocked_paused_and_operator_removed_steps_are_not_admitted(
    database: Database,
) -> None:
    _step(database, "blocked", "INFRA-9031", state="blocked", plan_priority=1)
    _step(database, "unauth", "INFRA-9032", authorized=False, plan_priority=1)
    _step(database, "paused", "INFRA-9033", plan_priority=1)
    _step(database, "removed", "INFRA-9034", plan_priority=1)
    queue = _queue(database)
    # The operator took these out of the queue: one paused, one completed
    # out of band. Neither row is ever deleted, and neither comes back.
    _manual_admit(database, "INFRA-9033")
    queue.transition("INFRA-9033", IssueState.PAUSED, actor="operator", reason="hold")
    _manual_admit(database, "INFRA-9034")
    queue.complete("INFRA-9034", reason="dropped", evidence="operator")
    linear = FakeLinear(
        {
            issue: ("Todo", 1)
            for issue in ("INFRA-9031", "INFRA-9032", "INFRA-9033", "INFRA-9034")
        }
    )

    await _tick(database, _auto_admit(database, linear, mark=6))

    assert _auto_admissions(database) == []
    assert linear.reads == []


@pytest.mark.asyncio
async def test_paused_project_admits_nothing(database: Database) -> None:
    _step(database, "a", "INFRA-9035", plan_priority=1)
    ProjectPauses(database, events=EventStore(database)).pause(
        PROJECT, reason="operator hold", actor="operator"
    )
    linear = FakeLinear({"INFRA-9035": ("Todo", 1)})

    await _tick(database, _auto_admit(database, linear, mark=6))

    assert _auto_admissions(database) == []
    assert linear.reads == []


# (d) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_step_with_unready_dependency_is_not_admitted(
    database: Database,
) -> None:
    _step(database, "first", "INFRA-9041", plan_priority=2)
    _step(database, "second", "INFRA-9042", plan_priority=1, after="first")
    linear = FakeLinear({"INFRA-9041": ("Todo", 2), "INFRA-9042": ("Todo", 1)})

    await _tick(database, _auto_admit(database, linear, mark=6))

    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9041"]
    assert "INFRA-9042" not in linear.reads


# (e) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_second_tick_is_a_no_op(database: Database) -> None:
    _step(database, "a", "INFRA-9051", plan_priority=1)
    _step(database, "b", "INFRA-9052", plan_priority=2)
    _step(database, "done", "INFRA-9053", plan_priority=3)
    linear = FakeLinear(
        {
            "INFRA-9051": ("Todo", 1),
            "INFRA-9052": ("Todo", 2),
            "INFRA-9053": ("Done", 3),
        }
    )
    auto_admit = _auto_admit(database, linear, mark=6)

    await _tick(database, auto_admit)
    first = _counts(database)
    await _tick(database, auto_admit)

    assert _counts(database) == first
    assert [a[0] for a in _auto_admissions(database)] == [
        "INFRA-9051",
        "INFRA-9052",
    ]


# (f) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_at_or_above_mark_admits_nothing(database: Database) -> None:
    _manual_admit(database, "INFRA-8061")
    _manual_admit(database, "INFRA-8062")
    _step(database, "a", "INFRA-9061", plan_priority=1)
    linear = FakeLinear({"INFRA-9061": ("Todo", 1)})
    before = _counts(database)

    await _tick(database, _auto_admit(database, linear, mark=2))

    assert _counts(database) == before
    assert linear.reads == []


@pytest.mark.asyncio
async def test_mark_zero_turns_the_step_off(database: Database) -> None:
    _step(database, "a", "INFRA-9062", plan_priority=1)
    linear = FakeLinear({"INFRA-9062": ("Todo", 1)})

    await _tick(database, _auto_admit(database, linear, mark=0))

    assert _auto_admissions(database) == []
    assert linear.reads == []


# (g) -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_manual_admit_yields_one_admission(
    database: Database, tmp_path: Path
) -> None:
    _step(database, "a", "INFRA-9071", plan_priority=1)
    _step(database, "b", "INFRA-9072", plan_priority=2)
    other = Database.open(tmp_path / "state.db")
    linear = FakeLinear({"INFRA-9071": ("Todo", 1), "INFRA-9072": ("Todo", 2)})

    def operator_queue_add(issue_ids: list[str]) -> None:
        # The operator's queue-add for the same issue commits on its own
        # connection after the tick picked its candidates.
        if "INFRA-9071" in issue_ids:
            _manual_admit(other, "INFRA-9071", priority=1)

    linear.on_read = operator_queue_add
    try:
        await _tick(database, _auto_admit(database, linear, mark=6))
    finally:
        other.close()

    rows = database.execute(
        "SELECT instruction_id FROM admitted_issues WHERE issue_id = ?",
        ("INFRA-9071",),
    ).fetchall()
    assert [row["instruction_id"] for row in rows] == ["manual-INFRA-9071"]
    events = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type = 'issue.admitted' "
        "AND aggregate_id = ?",
        ("INFRA-9071",),
    ).fetchone()[0]
    assert events == 1
    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9072"]


# Priority window -------------------------------------------------------


@pytest.mark.asyncio
async def test_urgent_issue_far_down_the_graph_is_admitted_first(
    database: Database,
) -> None:
    # Live shape: no plan priority anywhere. Eight steps in graph order;
    # the only Urgent issue was created last.
    issues: dict[str, tuple[str, int | None]] = {}
    for index in range(8):
        issue_id = f"INFRA-91{index:02d}"
        _step(database, f"s{index}", issue_id)
        issues[issue_id] = ("Todo", None if index % 2 else 4)
    issues["INFRA-9107"] = ("Todo", 1)
    linear = FakeLinear(issues)

    await _tick(database, _auto_admit(database, linear, mark=2))

    # Urgent first; then Low beats "No priority", graph order breaking ties.
    assert _auto_admissions(database) == [
        ("INFRA-9107", 1, "graph-auto-admit"),
        ("INFRA-9100", 4, "graph-auto-admit"),
    ]


# Fenced graph marks ----------------------------------------------------


@pytest.mark.asyncio
async def test_operator_block_during_the_tick_is_never_overwritten(
    database: Database, tmp_path: Path
) -> None:
    held = _step(database, "held", "INFRA-9111", plan_priority=1)
    _step(database, "open", "INFRA-9112", plan_priority=2)
    linear = FakeLinear({"INFRA-9111": ("Done", 1), "INFRA-9112": ("Todo", 2)})
    other = Database.open(tmp_path / "state.db")

    def operator_blocks(_issue_ids: list[str]) -> None:
        # The operator holds the step on their own connection after the
        # tick chose it as a candidate and before it marks it done.
        _graph(other).set_state(held, "blocked", reason="operator hold")

    linear.on_read = operator_blocks
    try:
        await _tick(database, _auto_admit(database, linear, mark=6))
    finally:
        other.close()

    assert _node_state(database, held) == "blocked"
    # The refused mark cost only that step: the tick still admitted.
    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9112"]
    marks = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'work_graph.node_state' AND aggregate_id = ?",
        (held,),
    ).fetchall()
    assert [json.loads(row["payload_json"])["state"] for row in marks] == ["blocked"]


def test_set_state_expected_state_is_a_compare_and_set(
    database: Database,
) -> None:
    node = _step(database, "a", "INFRA-9121", state="blocked")

    with pytest.raises(ValueError, match="no longer 'planned'"):
        _graph(database).set_state(node, "done", expected_state="planned")
    assert _node_state(database, node) == "blocked"
    with pytest.raises(ValueError, match="unknown roadmap node"):
        _graph(database).set_state("roadmap:missing", "done", expected_state="planned")


# Linear unreachable ----------------------------------------------------


@pytest.mark.asyncio
async def test_outage_stops_the_reads_after_one_failure(
    database: Database,
) -> None:
    for index in range(3):
        _step(database, f"s{index}", f"INFRA-913{index}", plan_priority=1)
    linear = FakeLinear({})
    linear.unreachable = True

    await _tick(database, _auto_admit(database, linear, mark=6))

    assert len(linear.calls) == 1


@pytest.mark.asyncio
async def test_issue_linear_does_not_return_is_skipped(
    database: Database,
) -> None:
    missing = _step(database, "gone", "INFRA-9141", plan_priority=1)
    _step(database, "open", "INFRA-9142", plan_priority=2)
    linear = FakeLinear({"INFRA-9142": ("Todo", 2)})

    await _tick(database, _auto_admit(database, linear, mark=6))

    assert _node_state(database, missing) == "planned"
    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9142"]


# Linear unreachable (retry) --------------------------------------------


@pytest.mark.asyncio
async def test_unreachable_linear_skips_without_writing(
    database: Database,
) -> None:
    done = _step(database, "done", "INFRA-9081", plan_priority=1)
    _step(database, "open", "INFRA-9082", plan_priority=2)
    linear = FakeLinear({"INFRA-9081": ("Done", 1), "INFRA-9082": ("Todo", 2)})
    linear.unreachable = True
    auto_admit = _auto_admit(database, linear, mark=6)
    before = _counts(database)

    await _tick(database, auto_admit)

    assert _counts(database) == before
    assert _node_state(database, done) == "planned"

    linear.unreachable = False
    await _tick(database, auto_admit)

    assert _node_state(database, done) == "done"
    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9082"]


# Configuration ---------------------------------------------------------


@pytest.mark.asyncio
async def test_project_without_the_key_admits_nothing(database: Database) -> None:
    _step(database, "a", "INFRA-9091", plan_priority=1)
    linear = FakeLinear({"INFRA-9091": ("Todo", 1)})
    before = _counts(database)

    await _tick(database, _auto_admit(database, linear, mark=None))

    assert _counts(database) == before
    assert linear.calls == []


def test_low_water_is_opt_in_per_project() -> None:
    def low_water(project: ProjectConfig) -> int:
        settings = SimpleNamespace(projects={PROJECT: project}, roles=None)
        return configured_low_water(settings, PROJECT)

    assert low_water(_project()) == 0
    assert low_water(_project(auto_admit_low_water=0)) == 0
    assert low_water(_project(auto_admit_low_water=12)) == 12
    assert configured_low_water(SimpleNamespace(projects={}), PROJECT) == 0
    with pytest.raises(ValidationError):
        _project(auto_admit_low_water=-1)


def test_linear_issue_parses_priority() -> None:
    data = {
        "issue": {
            "id": "lin-1",
            "identifier": "INFRA-1",
            "updatedAt": "2026-09-01T00:00:00Z",
            "priority": 2,
            "state": {"id": "s", "name": "Todo", "type": "unstarted"},
            "team": {"id": "t"},
        }
    }
    assert _parse_issue("INFRA-1", data).priority == 2
    data["issue"]["priority"] = 0  # Linear's "No priority"
    assert _parse_issue("INFRA-1", data).priority is None
    del data["issue"]["priority"]
    assert _parse_issue("INFRA-1", data).priority is None


def test_reader_batches_issue_reads_per_team() -> None:
    requests: list[dict[str, object]] = []

    def node(identifier: str, priority: int) -> dict[str, object]:
        return {
            "id": f"lin-{identifier}",
            "identifier": identifier,
            "updatedAt": "2026-09-01T00:00:00Z",
            "priority": priority,
            "state": {"id": "s", "name": "Todo", "type": "unstarted"},
            "assignee": None,
            "team": {"id": "t"},
        }

    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        requests.append(body["variables"])
        queries.append(body["query"])
        team = body["variables"]["team"]
        nodes = [
            node(f"{team}-{int(n)}", 2)
            for n in body["variables"]["numbers"]
            if int(n) != 404
        ]
        return httpx.Response(200, json={"data": {"issues": {"nodes": nodes}}})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    reader = LinearIssueReader("token", client=client)

    issues = reader.get_issues(["INFRA-1", "PR-7", "INFRA-2", "INFRA-404", "junk"])

    assert sorted(issues) == ["INFRA-1", "INFRA-2", "PR-7"]
    assert issues["PR-7"].priority == 2
    assert requests == [
        {"team": "INFRA", "numbers": [1, 2, 404], "first": 3},
        {"team": "PR", "numbers": [7], "first": 1},
    ]
    # INFRA-609: the batch read asks for each issue's own relations, whose
    # ``duplicate`` entries name the issue it duplicates.
    for query in queries:
        assert (
            "relations(first: 50) { nodes { type relatedIssue { identifier } } }"
            in query
        )


def test_duplicate_of_is_the_one_duplicate_relation() -> None:
    def parse(relations: object) -> str | None:
        issue: dict[str, object] = {
            "id": "lin-1",
            "identifier": "INFRA-1",
            "updatedAt": "2026-09-01T00:00:00Z",
            "state": {"id": "s", "name": "Duplicate", "type": "duplicate"},
            "team": {"id": "t"},
        }
        if relations is not None:
            issue["relations"] = relations
        return _parse_issue("INFRA-1", {"issue": issue}).duplicate_of

    def rel(kind: str, identifier: str) -> dict[str, object]:
        return {"type": kind, "relatedIssue": {"identifier": identifier}}

    assert parse(None) is None
    assert parse({"nodes": []}) is None
    assert parse({"nodes": [rel("related", "INFRA-2")]}) is None
    assert (
        parse({"nodes": [rel("related", "INFRA-2"), rel("duplicate", "INFRA-3")]})
        == "INFRA-3"
    )
    # Two different duplicate targets: ambiguous, never a guess.
    assert (
        parse({"nodes": [rel("duplicate", "INFRA-3"), rel("duplicate", "INFRA-4")]})
        is None
    )


def test_reader_batch_failure_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"message": "boom"}]})

    reader = LinearIssueReader(
        "token", client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    with pytest.raises(RuntimeError):
        reader.get_issues(["INFRA-1"])


# INFRA-601 correction 62e69fab packet 1 -----------------------------------

OPERATOR_ID = "5b1f0c1e-0f11-4e5a-9d11-0000000000a1"
RYAN_ID = "7c2e1d2f-1a22-4f6b-8e22-0000000000b2"


def _assignee_reader(assignees: dict[str, str | None]) -> LinearIssueReader:
    """The production batched reader over a schema-shaped ``IssuesByNumber``
    answer: every issue ``Todo``, Linear priority 3, with ``assignee``
    ``{"id": ...}`` or ``null``."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        team = body["variables"]["team"]
        nodes = []
        for number in body["variables"]["numbers"]:
            identifier = f"{team}-{int(number)}"
            assignee = assignees.get(identifier)
            nodes.append(
                {
                    "id": f"lin-{identifier}",
                    "identifier": identifier,
                    "updatedAt": "2026-09-01T00:00:00Z",
                    "priority": 3,
                    "state": {"id": "s-todo", "name": "Todo", "type": "unstarted"},
                    "assignee": None if assignee is None else {"id": assignee},
                    "team": {"id": f"team-{team}"},
                }
            )
        return httpx.Response(200, json={"data": {"issues": {"nodes": nodes}}})

    return LinearIssueReader(
        "token", client=httpx.Client(transport=httpx.MockTransport(handler))
    )


@pytest.mark.asyncio
async def test_an_issue_assigned_to_someone_else_waits_for_explicit_admission(
    database: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator.graph_auto_admit import ASSIGNED_ELSEWHERE_PREFIX
    from hermes_orchestrator.scheduler import graph_snapshot

    _step(database, "ryans", "INFRA-9601", plan_priority=1)
    _step(database, "mine", "INFRA-9602", plan_priority=2)
    _step(database, "open", "INFRA-9603", plan_priority=3)
    reader = _assignee_reader(
        {"INFRA-9601": RYAN_ID, "INFRA-9602": OPERATOR_ID, "INFRA-9603": None}
    )
    project = _project(auto_admit_low_water=5)
    settings = SimpleNamespace(projects={PROJECT: project}, roles=None)
    auto_admit = GraphAutoAdmit(
        database,
        queue=_queue(database),
        work_graph=_graph(database),
        linear_reads=reader,
        low_water=lambda project_key: configured_low_water(settings, project_key),
        slot_limits=lambda _project: 6,
        operator_assignee_id=OPERATOR_ID,
    )

    await _tick(database, auto_admit)

    # The operator's and the unassigned issue are admitted; ryan's is not.
    assert [a[0] for a in _auto_admissions(database)] == ["INFRA-9602", "INFRA-9603"]
    assert (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id = 'INFRA-9601'"
        ).fetchone()
        is None
    )
    graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)
    assert "issue:INFRA-9601" not in {node.node_id for node in graph.nodes}
    assert "issue:INFRA-9601" not in selection.selected
    assert "issue:INFRA-9602" in selection.selected

    # The daemon names the hold and the queue-add that admits it.
    err = capsys.readouterr().err
    command = (
        f"hermes-orchestrator queue-add INFRA-9601 --project {PROJECT} "
        "--priority 1 --operator-instruction <instruction-id>"
    )
    held = (
        f"graph auto-admit {PROJECT}: held INFRA-9601: "
        f"{ASSIGNED_ELSEWHERE_PREFIX} (Linear assignee {RYAN_ID})"
    )
    assert held in err and command in err
    parsed = cli_module._parser().parse_args(
        command.replace("<instruction-id>", "op-9601").split()[1:]
    )
    assert (parsed.command, parsed.issue_id, parsed.priority) == (
        "queue-add",
        "INFRA-9601",
        1,
    )

    # Replay: still held, never admitted, and not re-announced.
    before = _counts(database)
    report = auto_admit.tick(PROJECT)
    assert report.admitted == () and report.held_first == ()
    assert [issue for issue, _ in report.skipped] == ["INFRA-9601"]
    assert report.skipped[0][1].endswith(command)
    await _tick(database, auto_admit)
    assert "held INFRA-9601" not in capsys.readouterr().err
    assert _counts(database) == before

    # The operator admits it explicitly (queue-add's QueueService.admit):
    # now the graph offers it like any other ready issue.
    _manual_admit(database, "INFRA-9601", priority=1)
    graph, selection = graph_snapshot(database, PROJECT, now=NOW, slot_limit=6)
    assert "issue:INFRA-9601" in selection.selected



# INFRA-609 correction c6ba8c7a packet 2 ------------------------------------


def _duplicate_reader(
    statuses: dict[str, str], duplicates: dict[str, str]
) -> LinearIssueReader:
    """The production batched reader over a schema-shaped
    ``IssuesByNumber`` answer carrying each issue's ``relations``: a
    ``duplicate`` relation to ``duplicates[identifier]`` when named."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        team = body["variables"]["team"]
        nodes = []
        for number in body["variables"]["numbers"]:
            identifier = f"{team}-{int(number)}"
            if identifier not in statuses:
                continue
            target = duplicates.get(identifier)
            nodes.append(
                {
                    "id": f"lin-{identifier}",
                    "identifier": identifier,
                    "updatedAt": "2026-09-01T00:00:00Z",
                    "priority": 3,
                    "state": {
                        "id": f"s-{statuses[identifier]}",
                        "name": statuses[identifier],
                        "type": "unstarted",
                    },
                    "assignee": None,
                    "team": {"id": f"team-{team}"},
                    "relations": {
                        "nodes": [
                            {"type": "related", "relatedIssue": {"identifier": "X-1"}},
                            *(
                                [
                                    {
                                        "type": "duplicate",
                                        "relatedIssue": {"identifier": target},
                                    }
                                ]
                                if target
                                else []
                            ),
                        ]
                    },
                }
            )
        return httpx.Response(200, json={"data": {"issues": {"nodes": nodes}}})

    return LinearIssueReader(
        "token", client=httpx.Client(transport=httpx.MockTransport(handler))
    )


def _prerequisites(database: Database) -> set[tuple[str, str]]:
    rows = database.execute(
        "SELECT from_node, to_node FROM work_edges WHERE kind = 'prerequisite'"
    ).fetchall()
    return {(str(row["from_node"]), str(row["to_node"])) for row in rows}


def _cancellation(database: Database, node_id: str) -> tuple[str, str, str | None]:
    row = database.execute(
        "SELECT state, cancel_reason, replaced_by FROM work_nodes WHERE node_id = ?",
        (node_id,),
    ).fetchone()
    return (str(row["state"]), str(row["cancel_reason"]), row["replaced_by"])


def test_a_linear_duplicate_moves_its_dependants_onto_the_duplicate_target(
    database: Database,
) -> None:
    """GraphAutoAdmit's cancel marking reads Linear's duplicate relation
    and names the node it resolves to in this project as the
    replacement: a roadmap node bound to the target issue, else the
    target's admitted ``issue:`` node. The same transaction moves the
    dependant's link onto it. No relation, or one naming an issue this
    project does not hold, keeps today's behaviour: cancelled as a
    duplicate with no replacement, the link left gated."""

    canon = _step(database, "canon", "INFRA-9711", plan_priority=4)
    dup = _step(database, "dup", "INFRA-9712", plan_priority=1)
    waits = _step(database, "waits", "INFRA-9713", plan_priority=1, after="dup")
    dup_issue = _step(database, "dup-issue", "INFRA-9714", plan_priority=1)
    waits_issue = _step(
        database, "waits-issue", "INFRA-9715", plan_priority=1, after="dup-issue"
    )
    _manual_admit(database, "INFRA-9720")
    lonely = _step(database, "lonely", "INFRA-9716", plan_priority=1)
    waits_lonely = _step(
        database, "waits-lonely", "INFRA-9717", plan_priority=1, after="lonely"
    )
    foreign = _step(database, "foreign", "INFRA-9718", plan_priority=1)
    waits_foreign = _step(
        database, "waits-foreign", "INFRA-9719", plan_priority=1, after="foreign"
    )
    reader = _duplicate_reader(
        {
            "INFRA-9711": "Todo",
            "INFRA-9712": "Duplicate",
            "INFRA-9714": "Duplicate",
            "INFRA-9716": "Duplicate",
            "INFRA-9718": "Duplicate",
        },
        {
            "INFRA-9712": "INFRA-9711",
            "INFRA-9714": "INFRA-9720",
            "INFRA-9718": "OTHER-77",
        },
    )
    auto_admit = GraphAutoAdmit(
        database,
        queue=_queue(database),
        work_graph=_graph(database),
        linear_reads=reader,
        low_water=lambda _project: 10,
        slot_limits=lambda _project: 6,
        operator_assignee_id=OPERATOR_ID,
    )

    report = auto_admit.tick(PROJECT)

    assert set(report.marked) == {
        (dup, "cancelled"),
        (dup_issue, "cancelled"),
        (lonely, "cancelled"),
        (foreign, "cancelled"),
    }
    assert _cancellation(database, dup) == ("cancelled", "duplicate", canon)
    assert _cancellation(database, dup_issue) == (
        "cancelled",
        "duplicate",
        "issue:INFRA-9720",
    )
    assert _cancellation(database, lonely) == ("cancelled", "duplicate", None)
    assert _cancellation(database, foreign) == ("cancelled", "duplicate", None)
    assert _prerequisites(database) == {
        (canon, waits),
        ("issue:INFRA-9720", waits_issue),
        (lonely, waits_lonely),
        (foreign, waits_foreign),
    }

    # Replay: nothing left to mark, nothing written.
    before = _counts(database)
    assert auto_admit.tick(PROJECT).marked == ()
    assert _counts(database) == before
