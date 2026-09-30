"""INFRA-601 acceptance: the PR2 replay.

The live PR2 state, rebuilt from production writers where they exist:

* a red run of four merges onto the same failing base, each escalated to
  the Builder with its OWN ``ci_failure`` correction (the real
  ``CiSettlementTick`` Builder route with red-base coverage unreadable,
  exactly as the PR2 rows were filed) -- A is the run's repair, B, C and
  F only repeat its failure;
* one review (``codex_review``) correction on its own issue;
* four ready queued lanes;
* six worker slots, two held by active workers.

Every rework packet is planned by the production planner
(``LeadCorrectionOutbox.plan_rework_packets_in`` / ``deliver``). The
assertions go through the real entry points: ``build_graph`` /
``select_dispatch`` (``graph_snapshot``), the activation predicate
``cells._graph_selected_issue``, the refill sweep
``LeadTerminalWakes.commit_slot_refill``, the board
(``explain.build_board``) and the ``status --json`` CLI.

Every issue, PR, candidate sha, correction and worker has its own
identity; every Date-bearing row is stamped from one mutable clock.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cells import NO_WORKER_SLOT_REASON, _graph_selected_issue
from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.explain import build_board, render_board
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.red_run import RED_BASE_FOLDED_PREFIX, red_base_folds
from hermes_orchestrator.scheduler import (
    CORRECTION_SHARE_SKIP,
    WORKERS_BELOW_TARGET,
    graph_snapshot,
    is_correction_node,
    work_graph_command,
    worker_shortfall,
)
from hermes_orchestrator.verdicts import CorrectionPacket
from tests.integration.test_codex_merge_acceptance import (
    Acceptance,
    merge_sha_for,
)
from tests.test_ci_red_base_coverage import (
    BASE_JOBS,
    Clock,
    _corrections,
    _harness,
    _red,
    _stage_candidate,
)
from tests.test_ci_settlement import acceptance  # noqa: F401 - pytest fixture
from tests.test_cli import base_arguments, invoke
from tests.test_project_work_graph import text_worktree_identity

PROJECT = "demo"
LIMIT = 6

#: (issue id, candidate sha, PR number) of the red run, in merge order.
RUN = {
    "A": ("1ALL-6040", "a4" + "6040".ljust(38, "1"), 6040),
    "B": ("1ALL-6041", "b4" + "6041".ljust(38, "2"), 6041),
    "C": ("1ALL-6042", "c4" + "6042".ljust(38, "3"), 6042),
    "F": ("1ALL-6043", "f4" + "6043".ljust(38, "4"), 6043),
}
REVIEW_ISSUE = "1ALL-6050"
LANES = ("1ALL-6060", "1ALL-6061", "1ALL-6062", "1ALL-6063")
WORKERS = ("1ALL-6070", "1ALL-6071")
CELL = "cell-601"
SESSION = "60160160-1601-4601-8601-601601601601"


def _stamp(clock: Clock) -> str:
    return clock().isoformat()


def _insert_issue(
    connection: sqlite3.Connection,
    issue_id: str,
    *,
    state: str,
    priority: int,
    at: str,
) -> None:
    connection.execute(
        "INSERT INTO admitted_issues(issue_id, project_key, priority, state, "
        "instruction_id, dependency_ready, overlap_risk, admitted_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
        (issue_id, PROJECT, priority, state, f"chat-{issue_id}", at, at),
    )


def _lane_dir(root: Path, issue_id: str) -> str:
    """A real lane directory: the rework planner refuses a lease whose
    path is not a directory right now."""

    lane = root / "lanes" / f"demo-{issue_id.lower()}"
    lane.mkdir(parents=True, exist_ok=True)
    return str(lane)


def _insert_lease(
    connection: sqlite3.Connection, root: Path, issue_id: str, *, at: str
) -> str:
    path = _lane_dir(root, issue_id)
    connection.execute(
        "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
        "repo_path, path, branch, remote, state, acquired_at, updated_at, "
        "worktree_identity) VALUES (?, ?, ?, '/repo/demo', ?, ?, 'origin', "
        "'active', ?, ?, ?)",
        (
            f"lease-{issue_id}",
            PROJECT,
            issue_id,
            path,
            f"feature/{issue_id.lower()}",
            at,
            at,
            text_worktree_identity(path),
        ),
    )
    return path


async def _red_run(
    harness: Acceptance,
    tick: CiSettlementTick,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, str]:
    """Four merges onto one red base, each escalated with its own
    correction. Returns correction id per merge name."""

    monkeypatch.setattr(
        CiSettlementTick, "_red_base_coverage", lambda self, _p, _m: None
    )
    for name, (issue_id, sha, pr_number) in RUN.items():
        clock.advance(7)
        _stage_candidate(harness, issue_id, sha)
        outcome = await harness.submit(issue_id, sha=sha, pr_number=pr_number)
        assert outcome.state == "merged"
        assert outcome.merge_sha == merge_sha_for(sha)
        harness.ci.results[outcome.merge_sha] = _red(name, *BASE_JOBS)
        report = await tick.tick_project(PROJECT)
        assert report.builder_routes == (outcome.merge_sha,)
    ids = {
        name: str(
            next(
                row["correction_id"]
                for row in _corrections(harness)
                if row["issue_id"] == issue_id
            )
        )
        for name, (issue_id, _sha, _pr) in RUN.items()
    }
    assert len(set(ids.values())) == len(RUN)
    return ids


async def _pr2(
    harness: Acceptance, monkeypatch: pytest.MonkeyPatch
) -> tuple[Clock, dict[str, Any]]:
    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(harness, clock)
    ci_ids = await _red_run(harness, tick, clock, monkeypatch)
    outbox = LeadCorrectionOutbox(
        database=harness.database,
        events=harness.events,
        project_for_issue=lambda _issue_id: PROJECT,
        now=clock,
        worktree_identity=text_worktree_identity,
    )

    clock.advance(3)
    at = _stamp(clock)
    with harness.database.transaction() as connection:
        # The development seat the PR2 lead ran in: active and idle (a
        # Stop newer than its last turn start).
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, lane_role, state, "
            "profile_alias, session_id, created_at, updated_at) VALUES "
            "(?, ?, 'development', 'active', 'max-a', ?, ?, ?)",
            (CELL, PROJECT, SESSION, at, at),
        )
        # The review correction's issue, back in development on its lane.
        _insert_issue(
            connection, REVIEW_ISSUE, state="in_development", priority=1, at=at
        )
        _insert_lease(connection, harness.root, REVIEW_ISSUE, at=at)
        # Four ready lanes.
        for lane in LANES:
            _insert_issue(connection, lane, state="queued", priority=2, at=at)
        # Two active workers: each a reserved packet paired with its started
        # execution by tool_use_id, on its own in-development issue.
        for index, issue_id in enumerate(WORKERS):
            _insert_issue(
                connection, issue_id, state="in_development", priority=1, at=at
            )
            worktree = _insert_lease(connection, harness.root, issue_id, at=at)
            tool_use_id = f"toolu_601_{index}"
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "created_at, updated_at, worktree_identity, tool_use_id) "
                "VALUES (?, ?, ?, ?, ?, 1, 'sonnet', 'medium', ?, ?, '[]', "
                "'test_x', '[]', 'inv', 'note', 'reserved', ?, ?, ?, ?)",
                (
                    f"pkt-{issue_id}",
                    issue_id,
                    PROJECT,
                    CELL,
                    SESSION,
                    json.dumps([f"src/{issue_id.lower()}.py"]),
                    worktree,
                    at,
                    at,
                    text_worktree_identity(worktree),
                    tool_use_id,
                ),
            )
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, execution, "
                "state, started_at, completed_at, tool_use_id) VALUES "
                "(?, ?, 1, 'started', ?, NULL, ?)",
                (SESSION, f"child-{issue_id}", at, tool_use_id),
            )
        # The red run's lanes are real checkouts in production; here each
        # lease is repointed at a real directory (same lease row, same
        # issue) so the production planner can mint the packet identity.
        for issue_id, _sha, _pr in RUN.values():
            lane = _lane_dir(harness.root, issue_id)
            connection.execute(
                "UPDATE worktree_leases SET path = ?, worktree_identity = ? "
                "WHERE project_key = ? AND issue_id = ? AND state = 'active'",
                (lane, text_worktree_identity(lane), PROJECT, issue_id),
            )
        # The red run's corrections get their rework packets planned by the
        # production planner now that the development cell is active.
        for correction_id in ci_ids.values():
            plans = outbox.plan_rework_packets_in(connection, outbox.get(correction_id))
            assert plans and all(plan.planned for plan in plans), plans
    clock.advance(1)
    review_id = "corr-601-review"
    review_outbox = LeadCorrectionOutbox(
        database=harness.database,
        events=harness.events,
        project_for_issue=lambda _issue_id: PROJECT,
        now=clock,
        ids=lambda: review_id,
        worktree_identity=text_worktree_identity,
    )
    review_outbox.deliver(
        REVIEW_ISSUE,
        (
            CorrectionPacket(
                severity="Critical",
                repository="j-paterson/demo",
                branch=f"feature/{REVIEW_ISSUE.lower()}",
                pr_number=6050,
                reviewed_sha="e5" + "6050".ljust(38, "6"),
                evidence="the review found a missing guard",
                acceptance_criterion="the guard refuses typed",
                required_correction="add the guard",
                required_tests=("tests/test_guard.py::test_guard",),
            ),
        ),
        source="codex_review",
    )
    clock.advance(1)
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO events(event_id, event_type, aggregate_type, "
            "aggregate_id, occurred_at, actor, payload_json) VALUES "
            "('evt-stop-601', 'lead_turn.stopped', 'lead_session', ?, ?, "
            "'lead', '{}')",
            (SESSION, _stamp(clock)),
        )
    return clock, {"ci": ci_ids, "review": review_id, "tick": tick}


def _node(graph: Any, node_id: str) -> Any:
    return next(node for node in graph.nodes if node.node_id == node_id)


def _rework_nodes(graph: Any, correction_id: str) -> list[Any]:
    prefix = f"packet:rework:{correction_id}"
    return [
        node
        for node in graph.nodes
        if node.node_id == prefix or node.node_id.startswith(prefix + ":")
    ]


@pytest.mark.asyncio
async def test_pr2_replay_offers_the_lanes_with_one_repair_unit(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, ids = await _pr2(acceptance, monkeypatch)
    ci = ids["ci"]
    database = acceptance.database

    # -- one red-base failure is one repair unit ------------------------------
    folds = red_base_folds(database, PROJECT)
    assert set(folds) == {ci["B"], ci["C"], ci["F"]}
    assert {fold.unit_owner for fold in folds.values()} == {f"correction {ci['A']}"}

    graph, selection = graph_snapshot(database, PROJECT, now=clock(), slot_limit=LIMIT)
    assert graph.execution_slot_limit == LIMIT
    assert graph.active_worker_count == 2
    for name in ("B", "C", "F"):
        nodes = _rework_nodes(graph, ci[name])
        assert nodes, name
        for node in nodes:
            # Never selectable, never holding a slot.
            assert node.parked_reason.startswith(
                f"{RED_BASE_FOLDED_PREFIX} correction {ci['A']}"
            )
            assert node.dispatch_eligible is False
            assert node.node_id not in graph.eligible
            assert node.node_id not in selection.selected
    repair_units = {
        node.node_id.split(":")[2]
        for node in graph.nodes
        if node.node_id in graph.eligible and is_correction_node(node)
    }
    assert repair_units == {ci["A"], ids["review"]}

    # -- the selection offers the lanes; corrections take a fair share --------
    selected = [_node(graph, node_id) for node_id in selection.selected]
    workers = [
        node
        for node in selected
        if (node.execution_node or node.node_id).split(":", 1)[0] in {"issue", "packet"}
    ]
    assert len(workers) == LIMIT - 2
    corrections = [node for node in workers if is_correction_node(node)]
    lanes = [node.node_id for node in workers if not is_correction_node(node)]
    # The run's one unit and the review correction; the lanes in order.
    assert len(corrections) == 2  # ceil(4 free / 2)
    assert {node.node_id.split(":")[2] for node in corrections} == {
        ci["A"],
        ids["review"],
    }
    assert lanes == [f"issue:{lane}" for lane in LANES[:2]]
    waiting_lanes = [lane for lane in LANES if f"issue:{lane}" not in lanes]
    assert waiting_lanes

    # -- the activation refusal is truthful ------------------------------------
    allowed, reason = _graph_selected_issue(
        database,
        project_key=PROJECT,
        issue_id=waiting_lanes[0],
        now=clock(),
        slot_limit=LIMIT,
    )
    assert allowed is False
    assert reason is not None
    assert reason.startswith(f"{NO_WORKER_SLOT_REASON}: the 4 free of 6 worker slots")
    assert "(2 active)" in reason
    for node in workers:
        assert (node.execution_node or node.node_id) in reason
    assert reason.endswith(f"see {work_graph_command(PROJECT)}")
    assert "headroom" not in reason
    for lane in lanes:
        assert _graph_selected_issue(
            database,
            project_key=PROJECT,
            issue_id=lane.split(":", 1)[1],
            now=clock(),
            slot_limit=LIMIT,
        ) == (True, None)

    # -- status and the board name the shortfall -------------------------------
    shortfall = worker_shortfall(graph, selection)
    assert shortfall is not None
    assert (shortfall.name, shortfall.code) == (WORKERS_BELOW_TARGET,) * 2
    assert (shortfall.active, shortfall.target) == (2, LIMIT)
    assert shortfall.detail.startswith("workers below target: 2 of 6 active; ")
    assert shortfall.clear == work_graph_command(PROJECT)
    waiting = dict(shortfall.waiting)
    for lane in waiting_lanes:
        assert waiting[f"issue:{lane}"] == "no slot"
    board = build_board(database, PROJECT, now=clock(), slot_limit=LIMIT)
    assert board.workers_below_target == shortfall
    assert board.as_dict()["workers_below_target"] == shortfall.as_dict()
    assert f"WORKERS BELOW TARGET {shortfall.detail}" in render_board(board)


@pytest.mark.asyncio
async def test_pr2_replay_refill_nudges_the_selection_once(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock, _ids = await _pr2(acceptance, monkeypatch)
    database = acceptance.database
    serial = iter(f"wake-601-{index}" for index in range(1, 100))
    wakes = LeadTerminalWakes(
        database=database,
        events=acceptance.events,
        now=clock,
        ids=lambda: next(serial),
    )

    first = wakes.commit_slot_refill(PROJECT, slot_limit=LIMIT)
    assert first
    rows = database.execute(
        "SELECT turn_key FROM lead_terminal_wakes WHERE turn_key LIKE "
        "'slot-refill:%' ORDER BY created_at, rowid"
    ).fetchall()
    assert [str(row["turn_key"]) for row in rows] == [wake.turn_key for wake in first]
    # No folded correction is ever nudged.
    folded = set(red_base_folds(database, PROJECT))
    for wake in first:
        assert not any(cid in wake.turn_key for cid in folded)

    # Delivered and ignored: later sweeps with the same selection mint nothing.
    for wake in first:
        wakes.mark_delivered(wake.wake_id, consumer="test")
    for minutes in (2, 5, 9):
        clock.advance(minutes)
        assert wakes.commit_slot_refill(PROJECT, slot_limit=LIMIT) == ()
    assert database.scalar(
        "SELECT COUNT(*) FROM lead_terminal_wakes WHERE turn_key LIKE 'slot-refill:%'"
    ) == len(first)


@pytest.mark.asyncio
async def test_pr2_replay_status_json_names_the_shortfall(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``status --json`` over the replayed state database (copied into a
    configured tmp repo's state dir) carries the ``workers_below_target``
    row, and its human line names it."""

    clock, _ids = await _pr2(acceptance, monkeypatch)
    graph, selection = graph_snapshot(
        acceptance.database, PROJECT, now=clock(), slot_limit=LIMIT
    )
    expected = worker_shortfall(graph, selection)
    assert expected is not None

    repo = tmp_path / "status-repo"
    repo.mkdir()
    config = repo / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo}\n"
        "    integration_branch: main\n"
        "    github_repo: j-paterson/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    prompts = repo / "prompts"
    prompts.mkdir()
    for name in (
        "claude-lead.md",
        "claude-harness.md",
        "codex-merger.md",
        "claude-merger.md",
    ):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    state = repo / "state"
    state.mkdir()
    target = sqlite3.connect(state / "state.db")
    try:
        acceptance.database.execute("PRAGMA wal_checkpoint(FULL)")
        source = sqlite3.connect(acceptance.root / "state.db")
        try:
            source.backup(target)
        finally:
            source.close()
    finally:
        target.close()
    # ``status`` reads the wall clock; the shortfall of these rows does not
    # depend on it (no freshness gate on their graph eligibility).
    result = invoke([*base_arguments((repo, state)), "status", "--json"])
    assert result.exit_code == 0, result.stderr
    rows = json.loads(result.stdout)["workers_below_target"]
    assert len(rows) == 1
    [row] = rows
    assert row["name"] == row["code"] == WORKERS_BELOW_TARGET
    assert row["project_key"] == PROJECT
    assert (row["active"], row["target"]) == (2, LIMIT)
    assert row["detail"].startswith("workers below target: 2 of 6 active; ")
    assert row["clear"] == work_graph_command(PROJECT)
    assert {item["node_id"] for item in row["waiting"]} == {
        node_id for node_id, _reason in expected.waiting
    }

    human = invoke([*base_arguments((repo, state)), "status"])
    assert human.exit_code == 0, human.stderr
    assert "WORKERS BELOW TARGET: demo -- workers below target: 2 of 6" in human.stdout


def test_correction_share_skip_is_the_documented_prefix() -> None:
    assert CORRECTION_SHARE_SKIP == "correction share full"


# -- INFRA-601 critique: the run closes green --------------------------------

#: The green head that closes the red run.
GREEN = ("1ALL-6044", "d4" + "6044".ljust(38, "5"), 6044)


async def _merge_green(harness: Acceptance, clock: Clock) -> str:
    """A green merge on the PR2 red base, not yet recorded by any
    ci-settle tick. Returns the green merge sha."""

    issue_id, sha, pr_number = GREEN
    clock.advance(7)
    _stage_candidate(harness, issue_id, sha)
    outcome = await harness.submit(issue_id, sha=sha, pr_number=pr_number)
    assert outcome.state == "merged"
    harness.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    return str(outcome.merge_sha)


async def _close_green(
    harness: Acceptance,
    clock: Clock,
    tick: CiSettlementTick,
    monkeypatch: pytest.MonkeyPatch,
) -> str:
    """A green merge recorded by the real ci-settle tick: the run closes.
    That tick's own fold settlement fails soft here (``_settle_folded_red_
    base`` answers nothing, as on a read error), so the folds are left for
    the next tick. Returns the green merge sha."""

    green = await _merge_green(harness, clock)
    with monkeypatch.context() as held:
        held.setattr(
            CiSettlementTick, "_settle_folded_red_base", lambda self, _p: ((), ())
        )
        await tick.tick_project(PROJECT)
    return green


def _ledger_state(harness: Acceptance, name: str) -> str:
    return str(
        harness.database.scalar(
            "SELECT state FROM ci_merge_ledger WHERE candidate_sha = ?",
            (RUN[name][1],),
        )
    )


def _correction_row(harness: Acceptance, correction_id: str) -> tuple[Any, ...]:
    return tuple(
        harness.database.execute(
            "SELECT * FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
    )


def _settlement_events(harness: Acceptance, correction_id: str) -> int:
    return int(
        harness.database.scalar(
            "SELECT COUNT(*) FROM events WHERE aggregate_id = ? "
            "AND event_type = 'lead_correction.resolved'",
            (correction_id,),
        )
    )


def _resolution(harness: Acceptance, correction_id: str) -> dict[str, Any]:
    [row] = harness.database.execute(
        "SELECT payload_json FROM events WHERE aggregate_id = ? "
        "AND event_type = 'lead_correction.resolved'",
        (correction_id,),
    ).fetchall()
    return dict(json.loads(str(row["payload_json"])))


def _assert_dispatchable(graph: Any, correction_id: str) -> None:
    """Not parked as a fold: the correction is its own repair again."""

    nodes = _rework_nodes(graph, correction_id)
    assert nodes, correction_id
    for node in nodes:
        assert not (node.parked_reason or "").startswith(RED_BASE_FOLDED_PREFIX)
        assert node.dispatch_eligible is True, node.parked_reason


@pytest.mark.asyncio
async def test_a_fold_whose_row_stays_failed_after_green_is_dispatchable(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique blocking 1: the green lands but B's row stays ``failed``
    (its supersede was refused). The row is still open and red, so B is
    never a closed-run fold: it is the open run's own repair unit, not
    parked, and never settled -- nothing strands it."""

    clock, ids = await _pr2(acceptance, monkeypatch)
    ci = ids["ci"]
    tick = ids["tick"]
    green = await _close_green(acceptance, clock, tick, monkeypatch)
    assert _ledger_state(acceptance, "B") == "corrected"
    # B's supersede did not take: its row is failed again.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE ci_merge_ledger SET state = 'failed' WHERE candidate_sha = ?",
            (RUN["B"][1],),
        )

    folds = red_base_folds(acceptance.database, PROJECT)
    assert ci["B"] not in folds
    assert {folds[ci[name]].green_merge_sha for name in ("C", "F")} == {green}
    graph, _selection = graph_snapshot(
        acceptance.database, PROJECT, now=clock(), slot_limit=LIMIT
    )
    _assert_dispatchable(graph, ci["B"])
    b_before = _correction_row(acceptance, ci["B"])

    report = await tick.tick_project(PROJECT)

    assert report.settled_folded_corrections == (ci["C"], ci["F"])
    assert report.folded_settlement_refusals == ()
    for name in ("C", "F"):
        resolution = _resolution(acceptance, ci[name])
        assert resolution["resolution_reason"] == "red_base_repaired"
        assert resolution["corrective_merge_sha"] == green
    assert _correction_row(acceptance, ci["B"]) == b_before
    assert _settlement_events(acceptance, ci["B"]) == 0
    graph, _selection = graph_snapshot(
        acceptance.database, PROJECT, now=clock(), slot_limit=LIMIT
    )
    _assert_dispatchable(graph, ci["B"])


@pytest.mark.asyncio
async def test_a_refused_settlement_leaves_the_fold_dispatchable(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique blocking 1: a closed-run fold is never parked. When its
    settlement refuses (C's review moved off ``qa_rejected``), C writes
    nothing and its rework packet is dispatchable, not stranded behind a
    "green" park; B and F settle against the green."""

    clock, ids = await _pr2(acceptance, monkeypatch)
    ci = ids["ci"]
    tick = ids["tick"]
    green = await _merge_green(acceptance, clock)
    c_issue = RUN["C"][0]
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'merged' WHERE issue_id = ? "
            "AND state = 'qa_rejected'",
            (c_issue,),
        )
    c_before = _correction_row(acceptance, ci["C"])

    report = await tick.tick_project(PROJECT)  # records the green

    assert _ledger_state(acceptance, "C") == "corrected"

    assert report.folded_settlement_refusals == (
        (ci["C"], "escalation_not_restorable"),
    )
    assert report.settled_folded_corrections == (ci["B"], ci["F"])
    assert _correction_row(acceptance, ci["C"]) == c_before
    assert _settlement_events(acceptance, ci["C"]) == 0
    assert _resolution(acceptance, ci["B"])["corrective_merge_sha"] == green
    graph, _selection = graph_snapshot(
        acceptance.database, PROJECT, now=clock(), slot_limit=LIMIT
    )
    _assert_dispatchable(graph, ci["C"])


@pytest.mark.asyncio
async def test_a_fold_with_a_live_rework_worker_refuses_with_zero_writes(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique important 4: F's rework packet is reserved and its worker
    is running. The settlement refuses ``packet_in_flight`` for F with zero
    writes -- the worker owns the correction -- and settles B and C."""

    clock, ids = await _pr2(acceptance, monkeypatch)
    ci = ids["ci"]
    tick = ids["tick"]
    await _merge_green(acceptance, clock)
    [packet] = acceptance.database.execute(
        "SELECT packet_id FROM subagent_packets WHERE packet_id = ? "
        "OR packet_id LIKE ? ORDER BY created_at, rowid LIMIT 1",
        (f"rework:{ci['F']}", f"rework:{ci['F']}:%"),
    ).fetchall()
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET state = 'reserved', "
            "tool_use_id = 'toolu_601_f' WHERE packet_id = ?",
            (str(packet["packet_id"]),),
        )
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, "
            "state, started_at, completed_at, tool_use_id) VALUES "
            "(?, 'child-601-f', 1, 'started', ?, NULL, 'toolu_601_f')",
            (SESSION, _stamp(clock)),
        )
    f_before = _correction_row(acceptance, ci["F"])
    packets_before = acceptance.database.execute(
        "SELECT packet_id, state FROM subagent_packets WHERE packet_id LIKE ? "
        "ORDER BY packet_id",
        (f"rework:{ci['F']}%",),
    ).fetchall()

    report = await tick.tick_project(PROJECT)  # records the green

    assert _ledger_state(acceptance, "F") == "corrected"
    assert report.folded_settlement_refusals == ((ci["F"], "packet_in_flight"),)
    assert report.settled_folded_corrections == (ci["B"], ci["C"])
    assert _correction_row(acceptance, ci["F"]) == f_before
    assert _settlement_events(acceptance, ci["F"]) == 0
    assert [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT packet_id, state FROM subagent_packets WHERE packet_id LIKE ? "
            "ORDER BY packet_id",
            (f"rework:{ci['F']}%",),
        ).fetchall()
    ] == [tuple(row) for row in packets_before]
