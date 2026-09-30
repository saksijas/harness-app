"""INFRA-572: ``work-graph linear-reconcile`` -- the one reconciliation
that reports (and, with ``--apply``, closes) the gap between the durable
roadmap graph and Linear.

Every CLI-level case drives the real entry point (``cli.main`` through
``work-graph linear-reconcile``), with a fake Linear reader standing in
for ``LinearIssueReader`` (schema-shaped: distinct issue ids, states,
and -- for the new bulk read -- an ``updatedAt``-bearing pagination
proof at the ``LinearIssueReader.list_open_issues`` layer itself, below).
No test ever reaches the real Keychain or a real network socket.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

import hermes_orchestrator.cli as cli_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_plan_reconcile import (
    DEFAULT_STALE_DAYS,
    apply_closable,
    build_report,
)
from hermes_orchestrator.linear import LinearIssueReader
from hermes_orchestrator.project_work_graph import WorkGraphStore, roadmap_node_id
from hermes_orchestrator.queue import QueueService
from tests.test_cli import base_arguments, invoke

PROJECT = "demo"
#: ``ProjectConfig.linear_team`` in ``configured_repo``/``configured_repo_
#: with_linear`` -- the ALIAS into ``config/linear.yaml``'s ``teams:``
#: map, never itself a Linear team id (INFRA-572 critique item 1). Used
#: as-is by the two ``linear.py``-layer pagination tests below, which
#: call ``LinearIssueReader.list_open_issues`` directly and never touch
#: config resolution at all -- any opaque string is a valid argument at
#: that layer.
TEAM = "ENG"
#: The REAL Linear team id ``config/linear.yaml`` registers for ``TEAM``
#: in ``configured_repo_with_linear`` -- what
#: ``settings.linear.teams[project.linear_team].team_id`` resolves to,
#: and so the exact value a CLI-level test asserts the fake reader
#: actually received (never the bare alias ``TEAM``).
TEAM_ID = "team-eng-id"
_OLD_UPDATED_AT = "2020-01-01T00:00:00+00:00"


# --- Linear read layer (linear.py) --------------------------------------


def _node(identifier: str, *, state_type: str = "unstarted") -> dict[str, object]:
    return {
        "id": f"lin-{identifier}",
        "identifier": identifier,
        "updatedAt": "2026-09-01T00:00:00Z",
        "priority": 2,
        "state": {"id": f"state-{state_type}", "name": "Todo", "type": state_type},
        "assignee": None,
        "team": {"id": "team-eng"},
    }


def test_list_open_issues_paginates_and_filters_open_server_side() -> None:
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        # INFRA-572 critique item 5: "open" is filtered server-side on
        # ``state.type nin [completed, canceled]``, not merely trusted
        # from the fixture's own state types below.
        assert "state: { type: { nin:" in body["query"]
        assert '"completed"' in body["query"]
        assert '"canceled"' in body["query"]
        variables = body["variables"]
        requests.append(variables)
        assert variables["team"] == TEAM
        if variables["after"] is None:
            nodes = [_node("ENG-1"), _node("ENG-2")]
            page_info = {"hasNextPage": True, "endCursor": "cursor-1"}
        else:
            assert variables["after"] == "cursor-1"
            nodes = [_node("ENG-3")]
            page_info = {"hasNextPage": False, "endCursor": None}
        return httpx.Response(
            200,
            json={"data": {"issues": {"nodes": nodes, "pageInfo": page_info}}},
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    reader = LinearIssueReader("token", client=client)

    issues = reader.list_open_issues(TEAM)

    assert [issue.issue_id for issue in issues] == ["ENG-1", "ENG-2", "ENG-3"]
    assert len(requests) == 2


def test_list_open_issues_raises_past_the_page_bound() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "issues": {
                        "nodes": [_node("ENG-1")],
                        "pageInfo": {"hasNextPage": True, "endCursor": "next"},
                    }
                }
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    reader = LinearIssueReader("token", client=client)

    with pytest.raises(ValueError, match="more open issues"):
        reader.list_open_issues(TEAM)


# --- CLI: work-graph linear-reconcile ------------------------------------


class FakeIssue:
    def __init__(
        self,
        issue_id: str,
        status: str,
        *,
        assignee_id: str | None = None,
        priority: int = 3,
        duplicate_of: str | None = None,
    ) -> None:
        self.issue_id = issue_id
        self.status = status
        self.assignee_id = assignee_id
        self.priority = priority
        self.duplicate_of = duplicate_of


class FakeLinearReader:
    """Double for ``LinearIssueReader``: batched-by-id reads plus the new
    bulk open-issues read, schema-shaped with distinct ids and states."""

    def __init__(
        self,
        issues: dict[str, FakeIssue],
        open_issues: list[FakeIssue],
    ) -> None:
        self._issues = issues
        self._open_issues = open_issues
        self.get_issues_calls: list[list[str]] = []
        self.list_open_issues_calls: list[str] = []

    def get_issues(self, issue_ids: list[str]) -> dict[str, FakeIssue]:
        self.get_issues_calls.append(list(issue_ids))
        return {
            issue_id: self._issues[issue_id]
            for issue_id in issue_ids
            if issue_id in self._issues
        }

    def list_open_issues(self, team_id: str) -> list[FakeIssue]:
        self.list_open_issues_calls.append(team_id)
        return list(self._open_issues)


@pytest.fixture(autouse=True)
def _no_real_keychain(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let this suite reach the real Keychain -- ``Keychain()`` is
    replaced with a stub whose ``read`` returns a dummy token, and
    ``LinearIssueReader`` with a factory each test controls via
    ``_wire_linear``."""

    class _StubKeychain:
        def read(self, service: str, account: str) -> str:
            return "stub-token"

    monkeypatch.setattr(cli_module, "Keychain", _StubKeychain)


def _wire_linear(monkeypatch: pytest.MonkeyPatch, reader: FakeLinearReader) -> None:
    monkeypatch.setattr(cli_module, "LinearIssueReader", lambda token: reader)


@pytest.fixture
def configured_repo_with_linear(
    configured_repo: tuple[Path, Path],
) -> tuple[Path, Path]:
    """``configured_repo`` plus a valid ``config/linear.yaml`` registering
    the team ``demo``'s own ``linear_team: ENG`` aliases (see ``TEAM``/
    ``TEAM_ID`` above). Without this, ``settings.linear`` stays ``None``
    and the CLI can never resolve a team id at all -- every CLI-level
    test that exercises ``missing``/the resolved-team-id call needs it.
    """

    repo_root, state_dir = configured_repo
    (repo_root / "config" / "linear.yaml").write_text(
        "assignee_ids: {operator: user-operator, ryan: user-ryan}\n"
        "teams:\n"
        f"  {TEAM}:\n"
        f"    team_id: {TEAM_ID}\n"
        "    status_ids:\n"
        "      Todo: state-todo\n"
        "      In Development: state-development\n"
        "      Review: state-review\n"
        "      Done: state-done\n",
        encoding="utf-8",
    )
    return repo_root, state_dir


def _step(
    database: Database,
    slug: str,
    issue_id: str | None,
    *,
    state: str = "planned",
    updated_at: str | None = None,
) -> str:
    node_id = roadmap_node_id(slug)
    WorkGraphStore(database, events=EventStore(database)).upsert_node(
        node_id=node_id,
        project_key=PROJECT,
        title=f"step {slug}",
        issue_id=issue_id,
        state=state,
    )
    if updated_at is not None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE work_nodes SET updated_at = ? WHERE node_id = ?",
                (updated_at, node_id),
            )
    return node_id


def _admit(database: Database, issue_id: str) -> None:
    QueueService(database, EventStore(database), {PROJECT}).admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key=PROJECT,
            linear_priority=2,
            admitted_by="operator",
            instruction_id=f"manual-{issue_id}",
        )
    )


def _node_state(database: Database, node_id: str) -> str:
    row = database.execute(
        "SELECT state FROM work_nodes WHERE node_id = ?", (node_id,)
    ).fetchone()
    return str(row["state"])


def _event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def _node_state_events(database: Database) -> list[dict[str, object]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'work_graph.node_state' "
        "ORDER BY sequence"
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


@pytest.fixture
def seeded(
    configured_repo_with_linear: tuple[Path, Path],
) -> Iterator[tuple[list[str], Database]]:
    """Seeds the CLI's own state.db (``Database.open`` both creates and
    migrates it -- see ``test_work_graph_cli.py``'s identical idiom) with
    five roadmap nodes:

    * ``done`` (ENG-1): planned, unadmitted -- Linear answers Done -> closable.
    * ``gone`` (ENG-2): planned, unadmitted -- Linear answers Canceled -> closable.
    * ``open`` (ENG-3): planned, unadmitted, stale -- Linear answers Todo ->
      neither closable nor missing, but reported stale.
    * ``queued`` (ENG-4): planned, but ALREADY ADMITTED -- excluded from the
      closable candidate set entirely (never read from Linear at all),
      exactly like ``GraphAutoAdmit``'s own candidate query.
    * ``blank``: planned, no issue binding at all -- never a closable
      candidate (no issue id to read).

    ``ENG-5`` is left out of the graph and out of ``admitted_issues``
    entirely, and Linear's bulk read reports it open: the ``missing`` case.
    """

    _, state_dir = configured_repo_with_linear
    database = Database.open(state_dir / "state.db")
    try:
        node_ids = [
            _step(database, "done", "ENG-1"),
            _step(database, "gone", "ENG-2"),
            _step(database, "open", "ENG-3", updated_at=_OLD_UPDATED_AT),
            _step(database, "queued", "ENG-4"),
            _step(database, "blank", None),
        ]
        _admit(database, "ENG-4")
        yield node_ids, database
    finally:
        database.close()


def _fake_reader() -> FakeLinearReader:
    return FakeLinearReader(
        issues={
            "ENG-1": FakeIssue("ENG-1", "Done"),
            "ENG-2": FakeIssue("ENG-2", "Canceled"),
            "ENG-3": FakeIssue("ENG-3", "Todo"),
        },
        open_issues=[
            FakeIssue("ENG-3", "Todo"),
            FakeIssue("ENG-5", "Backlog"),
        ],
    )


def test_dry_run_reports_all_three_sets_and_writes_nothing(
    seeded: tuple[list[str], Database],
    monkeypatch: pytest.MonkeyPatch,
    configured_repo_with_linear: tuple[Path, Path],
) -> None:
    node_ids, database = seeded
    done_node, gone_node, open_node, queued_node, blank_node = node_ids
    reader = _fake_reader()
    _wire_linear(monkeypatch, reader)
    events_before = _event_count(database)

    result = invoke(
        [
            *base_arguments(configured_repo_with_linear),
            "work-graph",
            "linear-reconcile",
            "--project",
            PROJECT,
            "--json",
        ]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["closable"]["count"] == 2
    closable_ids = {item["node_id"]: item for item in payload["closable"]["items"]}
    assert closable_ids[done_node]["target_state"] == "done"
    assert closable_ids[done_node]["issue_id"] == "ENG-1"
    assert closable_ids[gone_node]["target_state"] == "cancelled"
    assert closable_ids[gone_node]["issue_id"] == "ENG-2"

    assert payload["missing"]["count"] == 1
    assert payload["missing"]["items"] == [{"issue_id": "ENG-5", "status": "Backlog"}]

    stale_ids = {item["node_id"] for item in payload["stale"]["items"]}
    assert open_node in stale_ids
    assert payload["stale_days"] == DEFAULT_STALE_DAYS
    assert payload["closable"]["error"] is None
    assert payload["missing"]["error"] is None

    # ENG-4's node was never even read from Linear: already admitted, so
    # not a candidate at all (the same "never admitted" gap GraphAutoAdmit
    # targets).
    read_ids = {issue_id for call in reader.get_issues_calls for issue_id in call}
    assert "ENG-4" not in read_ids
    assert queued_node  # kept for readability; excluded above
    assert blank_node  # no issue id -> never a candidate either

    # INFRA-572 critique item 1: the CLI must resolve
    # settings.linear.teams[project.linear_team].team_id (TEAM_ID) and
    # hand THAT to the reader -- never the bare project.linear_team
    # alias (TEAM) the fake would silently have accepted too.
    assert reader.list_open_issues_calls == [TEAM_ID]

    # Dry run: not one row changed, not one event was written.
    for node_id in (done_node, gone_node, open_node, queued_node, blank_node):
        assert _node_state(database, node_id) == "planned"
    assert _event_count(database) == events_before


def test_apply_closes_exactly_done_and_canceled_and_is_idempotent(
    seeded: tuple[list[str], Database],
    monkeypatch: pytest.MonkeyPatch,
    configured_repo_with_linear: tuple[Path, Path],
) -> None:
    node_ids, database = seeded
    done_node, gone_node, open_node, queued_node, blank_node = node_ids
    _wire_linear(monkeypatch, _fake_reader())

    first = invoke(
        [
            *base_arguments(configured_repo_with_linear),
            "work-graph",
            "linear-reconcile",
            "--project",
            PROJECT,
            "--apply",
            "--json",
        ]
    )

    assert first.exit_code == 0, first.output
    payload = json.loads(first.stdout)
    assert sorted(item["node_id"] for item in payload["apply"]["applied"]) == sorted(
        [done_node, gone_node]
    )
    assert payload["apply"]["skipped"] == []
    assert _node_state(database, done_node) == "done"
    assert _node_state(database, gone_node) == "cancelled"
    # Untouched: still open in Linear, no issue binding, or already admitted.
    assert _node_state(database, open_node) == "planned"
    assert _node_state(database, queued_node) == "planned"
    assert _node_state(database, blank_node) == "planned"

    marks = _node_state_events(database)
    assert sorted((m["node_id"], m["state"]) for m in marks) == sorted(
        [(done_node, "done"), (gone_node, "cancelled")]
    )
    events_after_first = _event_count(database)

    # Replay: build_report's candidate query only ever selects nodes still
    # 'planned', so a second run finds nothing left to close -- idempotent
    # with zero further writes, not merely "no error".
    second = invoke(
        [
            *base_arguments(configured_repo_with_linear),
            "work-graph",
            "linear-reconcile",
            "--project",
            PROJECT,
            "--apply",
            "--json",
        ]
    )

    assert second.exit_code == 0, second.output
    second_payload = json.loads(second.stdout)
    assert second_payload["closable"]["count"] == 0
    assert second_payload["apply"]["applied"] == []
    assert second_payload["apply"]["skipped"] == []
    assert _node_state(database, done_node) == "done"
    assert _node_state(database, gone_node) == "cancelled"
    assert _event_count(database) == events_after_first


def test_no_linear_flag_skips_linear_reads_and_still_reports_stale(
    seeded: tuple[list[str], Database],
    monkeypatch: pytest.MonkeyPatch,
    configured_repo_with_linear: tuple[Path, Path],
) -> None:
    """INFRA-572's own dry-run instruction: an environment with no
    Linear/Keychain access still gets the graph-side output."""

    node_ids, _database = seeded
    _, _, open_node, _, _ = node_ids
    reader = _fake_reader()
    _wire_linear(monkeypatch, reader)

    result = invoke(
        [
            *base_arguments(configured_repo_with_linear),
            "work-graph",
            "linear-reconcile",
            "--project",
            PROJECT,
            "--no-linear",
            "--json",
        ]
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["closable"]["count"] == 0
    assert payload["closable"]["items"] == []
    assert payload["closable"]["error"] is not None
    assert payload["missing"]["count"] == 0
    assert payload["missing"]["items"] == []
    assert payload["missing"]["error"] is not None
    assert {item["node_id"] for item in payload["stale"]["items"]} == {open_node}
    # Linear was never touched at all.
    assert reader.get_issues_calls == []
    assert reader.list_open_issues_calls == []


def test_unknown_project_is_refused(configured_repo: tuple[Path, Path]) -> None:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "work-graph",
            "linear-reconcile",
            "--project",
            "does-not-exist",
            "--no-linear",
            "--json",
        ]
    )

    assert result.exit_code == 2
    assert "unknown project" in result.stderr


# --- build_report()/apply_closable() directly ----------------------------
#
# INFRA-572 critique items 2 and 4: these two exercise ``build_report``/
# ``apply_closable`` straight (no CLI, no config/settings) since neither
# case is about the CLI's own team-id resolution or argument plumbing --
# it's about ``_known_issue_ids``'s cross-project union and
# ``apply_closable``'s CAS, both pure ``database``-level behaviour.


def test_known_issue_ids_span_every_project_sharing_one_team(
    tmp_path: Path,
) -> None:
    """Several projects share one Linear team in production
    (agent-orchestration, harness-runtime-environments, harness-delivery-
    migration and harness-lab all route through ``infrastructure``), so
    an issue already added under a SIBLING project's graph must not be
    reported ``missing`` just because THIS project's own graph does not
    carry it. ``_known_issue_ids`` is a flat, unscoped union across every
    project's ``work_nodes``/``admitted_issues`` -- proven here by
    seeding the known issue under ``proj-a`` and building the report for
    the unrelated ``proj-b``."""

    database = Database.open(tmp_path / "state.db")
    try:
        work_graph = WorkGraphStore(database, events=EventStore(database))
        work_graph.upsert_node(
            node_id=roadmap_node_id("sibling"),
            project_key="proj-a",
            title="sibling project's own step",
            issue_id="ENG-100",
            state="done",
        )

        team_reads = FakeLinearReader(
            issues={},
            open_issues=[
                # Known via proj-a's own node: not missing for proj-b.
                FakeIssue("ENG-100", "Todo"),
                # Known nowhere at all: genuinely missing.
                FakeIssue("ENG-200", "Todo"),
            ],
        )

        report = build_report(
            database,
            project_key="proj-b",
            linear_reads=None,
            team_reads=team_reads,
            team_id="team-shared",
        )

        assert [issue.issue_id for issue in report.missing] == ["ENG-200"]
        assert report.missing_error is None
    finally:
        database.close()


def test_apply_closable_skips_a_node_a_competing_mutation_already_moved(
    tmp_path: Path,
) -> None:
    """INFRA-572 critique item 4: ``build_report`` and ``apply_closable``
    are two separate steps, and a report can go stale between them --
    an operator (or anything else) can move a node off ``planned`` in
    the gap. ``apply_closable``'s ``expected_state='planned'`` CAS must
    catch this: the node is recorded ``skipped`` rather than raising,
    its state is left EXACTLY as the competing mutation left it (not
    reverted, not forced closed), and not one additional event is
    written for it."""

    database = Database.open(tmp_path / "state.db")
    try:
        work_graph = WorkGraphStore(database, events=EventStore(database))
        node_id = _step(database, "racy", "ENG-9")

        reader = FakeLinearReader(
            issues={"ENG-9": FakeIssue("ENG-9", "Done")},
            open_issues=[],
        )
        report = build_report(
            database,
            project_key=PROJECT,
            linear_reads=reader,
            team_reads=None,
            team_id=None,
        )
        assert [step.node_id for step in report.closable] == [node_id]

        # The competing mutation: happens strictly AFTER the report was
        # built, strictly BEFORE apply_closable runs.
        work_graph.set_state(node_id, "blocked", reason="operator hold")
        events_before_apply = _event_count(database)

        result = apply_closable(work_graph, report.closable)

        assert result.applied == ()
        assert [node for node, _reason in result.skipped] == [node_id]
        assert _node_state(database, node_id) == "blocked"
        assert _event_count(database) == events_before_apply
    finally:
        database.close()


def test_team_issues_query_declares_team_as_linear_id() -> None:
    # Linear compares ``team.id`` with an ``ID`` comparator; a ``String!``
    # variable is refused live with 400 GRAPHQL_VALIDATION_FAILED, which
    # left ``missing`` reported as a failed read on every real run.
    from hermes_orchestrator.linear import _TEAM_ISSUES_QUERY

    assert "query TeamIssues($team: ID!," in _TEAM_ISSUES_QUERY


def test_auto_admitted_issue_reassigned_elsewhere_is_parked_and_shown(
    configured_repo_with_linear: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-601 I3/M1: GraphAutoAdmit admits an unassigned issue; Linear
    later assigns it to someone else. ``linear-reconcile --apply`` parks
    it (the graph no longer offers it) with a reason ``work-graph show``
    displays; an operator-assigned auto admission and an explicit
    operator admission are left alone, and a replay writes nothing."""

    from datetime import UTC, datetime

    from hermes_orchestrator.graph_auto_admit import (
        ASSIGNED_ELSEWHERE_PREFIX,
        GraphAutoAdmit,
    )
    from hermes_orchestrator.scheduler import graph_snapshot

    _, state_dir = configured_repo_with_linear
    database = Database.open(state_dir / "state.db")
    try:
        taken = _step(database, "taken", "ENG-7")
        mine = _step(database, "mine", "ENG-8")
        manual = _step(database, "manual", "ENG-9")
        _admit(database, "ENG-9")
        unassigned = FakeLinearReader(
            issues={i: FakeIssue(i, "Todo") for i in ("ENG-7", "ENG-8")},
            open_issues=[],
        )
        report = GraphAutoAdmit(
            database,
            queue=QueueService(database, EventStore(database), {PROJECT}),
            work_graph=WorkGraphStore(database, events=EventStore(database)),
            linear_reads=unassigned,
            low_water=lambda _project: 3,
            slot_limits=lambda _project: 6,
            operator_assignee_id="user-operator",
        ).tick(PROJECT)
        assert sorted(report.admitted) == ["ENG-7", "ENG-8"]

        def selected() -> set[str]:
            _, selection = graph_snapshot(
                database, PROJECT, now=datetime.now(UTC), slot_limit=6
            )
            return set(selection.selected)

        assert {"issue:ENG-7", "issue:ENG-8", "issue:ENG-9"} <= selected()

        _wire_linear(
            monkeypatch,
            FakeLinearReader(
                issues={},
                open_issues=[
                    FakeIssue("ENG-7", "Todo", assignee_id="user-ryan"),
                    FakeIssue("ENG-8", "Todo", assignee_id="user-operator"),
                    FakeIssue("ENG-9", "Todo", assignee_id="user-ryan"),
                ],
            ),
        )
        command = [
            *base_arguments(configured_repo_with_linear),
            "work-graph",
            "linear-reconcile",
            "--project",
            PROJECT,
            "--apply",
            "--json",
        ]
        first = invoke(command)
        assert first.exit_code == 0, first.output
        payload = json.loads(first.stdout)
        held = payload["assigned_elsewhere"]["items"]
        assert [(item["node_id"], item["assignee_id"]) for item in held] == [
            (taken, "user-ryan")
        ]
        assert payload["apply_assigned_elsewhere"]["applied"] == [
            {"node_id": taken, "state": "blocked"}
        ]
        assert _node_state(database, taken) == "blocked"
        assert _node_state(database, mine) == "planned"
        assert _node_state(database, manual) == "planned"

        assert "issue:ENG-7" not in selected()
        assert {"issue:ENG-8", "issue:ENG-9"} <= selected()

        shown = invoke(
            [
                *base_arguments(configured_repo_with_linear),
                "work-graph",
                "show",
                "--project",
                PROJECT,
            ]
        )
        assert shown.exit_code == 0, shown.output
        assert (
            f"blocked: {ASSIGNED_ELSEWHERE_PREFIX} (Linear assignee user-ryan)"
            in shown.stdout
        )

        events = _event_count(database)
        replay = invoke(command)
        assert replay.exit_code == 0, replay.output
        assert json.loads(replay.stdout)["assigned_elsewhere"]["count"] == 0
        assert _event_count(database) == events
    finally:
        database.close()
