"""INFRA-563 part 4: a graph_blocked wake whose only cause is a stale
binding revision is renewed automatically, with a journaled receipt.

Every test runs through the real entry point that evaluates
``graph_blocked`` -- :meth:`CodexMerger.register_wake` (the claim) or
:meth:`CodexMerger.renew_stale_review_bindings` (what the release pass,
``MergerTurnService._release_one``, calls before its decision hold) --
against a migrated database, with a project, issue and node id that are
all distinct.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from hermes_orchestrator import graph_lifecycle
from hermes_orchestrator.codex_merger import MERGER_GRAPH_BLOCKED_EVENT, CodexMerger
from hermes_orchestrator.coordinator_actions import (
    CoordinatorActionRequest,
    pending_coordinator_action,
    request_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import (
    BINDING_AUTO_RENEWED_EVENT,
    STALE_BINDING_REASON,
    bind_node,
    renew_stale_binding_in,
)
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    issue_node_id,
    review_readiness,
)
from tests.test_codex_merger import database, merger, rpc, stored_thread
from tests.test_project_work_graph import NOW, PROJECT, seed_issue
from tests.test_review_admission_readiness import _snapshot, _wake

__all__ = ["database", "merger", "rpc"]

ISSUE = "ENG-563"
OTHER_ISSUE = "ENG-564"
NODE = "roadmap:infra563-scope-alias"
EVENT = "evt-renew-1"
CLAIMS = (
    "linear-issue:2ef4e4df-0000-4000-8000-000000000563",
    "linear-url:https://linear.example/issue/ENG-563",
)
SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")


def _store(database: Database) -> WorkGraphStore:
    return WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)


def _stale_binding(
    database: Database,
    *,
    bound: dict[str, Any] | None = None,
    acceptance: str | None = None,
    **node_changes: Any,
) -> None:
    """Bind NODE to ISSUE at revision 1, then re-upsert the node so the
    binding's scope hash is stale -- by default exactly what a plan
    re-import did to 1ALL-3025 (its declared claims dropped to none).
    ``bound`` adds scope fields to the node as it was BOUND (and, unless
    ``node_changes`` overrides them, as re-imported); ``acceptance``
    sets its committed acceptance text."""

    assert PROJECT != ISSUE != NODE
    seed_issue(database, ISSUE, state="review")
    store = _store(database)
    store.upsert_node(
        node_id=NODE,
        project_key=PROJECT,
        title="Scope alias",
        issue_id=ISSUE,
        claims=CLAIMS,
        **(bound or {}),
    )
    if acceptance is not None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE work_nodes SET acceptance = ? WHERE node_id = ?",
                (acceptance, NODE),
            )
    bind_node(
        database,
        node_id=NODE,
        execution_node=issue_node_id(ISSUE),
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    fields: dict[str, Any] = {
        "node_id": NODE,
        "project_key": PROJECT,
        "title": "Scope alias (re-imported)",
        "issue_id": ISSUE,
        "claims": (),
        **(bound or {}),
    }
    fields.update(node_changes)
    store.upsert_node(**fields)


def _binding(database: Database) -> dict[str, Any]:
    row = database.execute(
        "SELECT * FROM work_node_bindings WHERE node_id = ?", (NODE,)
    ).fetchone()
    return dict(row)


def _events(database: Database, event_type: str) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def _readiness(database: Database) -> Any:
    return review_readiness(database, project_key=PROJECT, issue_id=ISSUE, now=NOW)


def _register(merger: CodexMerger, tmp_path: Path) -> Any:
    root = tmp_path / "wake-manifests"
    event = _wake(root, event_id=EVENT, issue_id=ISSUE, branch="feature/eng-563")
    return merger.register_wake(PROJECT, event, manifest=_snapshot(event, root))


def test_stale_binding_on_unchanged_execution_node_is_renewed_and_wake_proceeds(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    _stale_binding(database)
    before = _binding(database)
    assert before["revision"] == 1
    held = _readiness(database)
    assert held.reason == STALE_BINDING_REASON
    assert held.node_id == NODE

    registration = _register(merger, tmp_path)

    assert registration.state == "pending"
    assert registration.claim_token is not None
    after = _binding(database)
    assert after["revision"] == 2
    assert after["execution_node"] == before["execution_node"]
    assert after["completion_json"] == before["completion_json"]
    assert after["scope_hash"] != before["scope_hash"]
    assert _readiness(database).permitted
    receipts = _events(database, BINDING_AUTO_RENEWED_EVENT)
    assert len(receipts) == 1
    assert receipts[0]["node_id"] == NODE
    assert receipts[0]["project_key"] == PROJECT
    assert receipts[0]["issue_id"] == ISSUE
    assert receipts[0]["execution_node"] == issue_node_id(ISSUE)
    assert (receipts[0]["from_revision"], receipts[0]["to_revision"]) == (1, 2)
    assert receipts[0]["from_scope_hash"] == before["scope_hash"]
    assert receipts[0]["to_scope_hash"] == after["scope_hash"]
    assert receipts[0]["trigger"] == {"source": "register_wake", "event_id": EVENT}
    # The renewal IS ``work-graph bind``: its own binding_changed event.
    changed = _events(database, "work_graph.binding_changed")
    assert [payload["revision"] for payload in changed] == [1, 2]
    assert _events(database, MERGER_GRAPH_BLOCKED_EVENT) == []


def test_release_pass_renewal_resolves_the_hold_decision_then_wake_proceeds(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """The 1ALL-3025 shape: the wake was already held and a graph_blocked
    coordinator action filed for it; the release pass's renewal cures
    the binding AND resolves that decision, so the next pass claims."""

    from tests.test_coordinator_actions import seed_cell

    stored_thread(database)
    _stale_binding(database)
    seed_cell(database, project_key=PROJECT, session_id=SESSION_ID)
    events = EventStore(database)
    decisions = OperatorDecisions(database, now=lambda: NOW)
    wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)

    def file(work_ref: str) -> str:
        return request_coordinator_action(
            database,
            decisions=decisions,
            inbox_wakes=wakes,
            events=events,
            request=CoordinatorActionRequest(
                project_key=PROJECT,
                issue_id=ISSUE,
                requesting_role="merger",
                cell_id="cell-1",
                session_id=str(SESSION_ID),
                blocker_code="graph_blocked",
                detail=STALE_BINDING_REASON,
                work_ref=work_ref,
                suggested_next_action="resolve graph_blocked",
            ),
        ).decision_id

    decision_id = file(EVENT)
    other_decision_id = file("evt-some-other-wake")
    root = tmp_path / "wake-manifests"
    event = _wake(root, event_id=EVENT, issue_id=ISSUE, branch="feature/eng-563")

    assert merger.renew_stale_review_bindings(PROJECT, event, source="release")

    assert _binding(database)["revision"] == 2
    assert (
        pending_coordinator_action(
            database,
            project_key=PROJECT,
            issue_id=ISSUE,
            requesting_role="merger",
            work_ref=EVENT,
        )
        is None
    )
    resolved = database.execute(
        "SELECT status, answer FROM operator_decisions WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert (resolved["status"], resolved["answer"]) == ("approved", "retry")
    # Only THIS wake's decision -- never another wake's.
    other = database.execute(
        "SELECT status FROM operator_decisions WHERE decision_id = ?",
        (other_decision_id,),
    ).fetchone()
    assert other["status"] == "pending"
    receipts = _events(database, BINDING_AUTO_RENEWED_EVENT)
    assert [r["trigger"] for r in receipts] == [
        {"source": "release", "event_id": EVENT}
    ]

    registration = merger.register_wake(PROJECT, event, manifest=_snapshot(event, root))
    assert registration.state == "pending"
    assert registration.claim_token is not None
    assert len(_events(database, BINDING_AUTO_RENEWED_EVENT)) == 1


@pytest.mark.parametrize(
    ("change", "refusal", "reason"),
    [
        ({"issue_id": OTHER_ISSUE}, "execution_node_changed", STALE_BINDING_REASON),
        (
            {"deliverable": "a different deliverable"},
            "scope_changed",
            STALE_BINDING_REASON,
        ),
        ({"optional": True}, "scope_changed", STALE_BINDING_REASON),
        (
            {"claims": (*CLAIMS, "resource:shared-db")},
            "claims_widened",
            STALE_BINDING_REASON,
        ),
        ({"authorized": False}, "scope_changed", STALE_BINDING_REASON),
    ],
)
def test_a_real_scope_change_still_holds_with_zero_renewal_writes(
    merger: CodexMerger,
    database: Database,
    tmp_path: Path,
    change: dict[str, Any],
    refusal: str,
    reason: str,
) -> None:
    stored_thread(database)
    seed_issue(database, OTHER_ISSUE, state="queued")
    _stale_binding(database, **change)
    before = _binding(database)

    registration = _register(merger, tmp_path)

    assert registration.state == "graph_blocked"
    assert registration.claim_token is None
    assert _binding(database) == before
    assert _events(database, BINDING_AUTO_RENEWED_EVENT) == []
    assert [p["revision"] for p in _events(database, "work_graph.binding_changed")] == [
        1
    ]
    blocked = _events(database, MERGER_GRAPH_BLOCKED_EVENT)
    assert [(b["reason"], b["node_id"]) for b in blocked] == [(reason, NODE)]
    # Correction e8be1591 packet 3: the event carries WHY the automatic
    # renewal refused, with the revision an explicit bind must name.
    assert blocked[0]["auto_renewal"] == {
        "node_id": NODE,
        "refusal": refusal,
        "revision": 1,
    }
    with database.transaction() as connection:
        outcome = renew_stale_binding_in(
            connection, node_id=NODE, now=NOW, trigger={"source": "test"}
        )
    assert outcome.renewed is False
    assert outcome.refusal == refusal

    # Replaying the held wake writes nothing at all.
    count = _event_count(database)
    assert _register(merger, tmp_path).state == "graph_blocked"
    assert _event_count(database) == count
    assert _binding(database) == before


def test_replay_after_renewal_writes_nothing_new(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    _stale_binding(database)
    assert _register(merger, tmp_path).claim_token is not None
    renewed = _binding(database)
    receipts = _events(database, BINDING_AUTO_RENEWED_EVENT)
    changed = _events(database, "work_graph.binding_changed")
    root = tmp_path / "wake-manifests"
    event = _wake(root, event_id=EVENT, issue_id=ISSUE, branch="feature/eng-563")

    count = _event_count(database)
    assert merger.renew_stale_review_bindings(PROJECT, event, source="release")
    with database.transaction() as connection:
        outcome = renew_stale_binding_in(
            connection, node_id=NODE, now=NOW, trigger={"source": "replay"}
        )
    assert outcome.renewed is False
    assert outcome.refusal == "not_stale"
    assert _event_count(database) == count

    _register(merger, tmp_path)
    assert _binding(database) == renewed
    assert _events(database, BINDING_AUTO_RENEWED_EVENT) == receipts
    assert _events(database, "work_graph.binding_changed") == changed


def test_operator_renewal_first_leaves_nothing_for_the_automatic_one(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    _stale_binding(database)
    bind_node(
        database,
        node_id=NODE,
        execution_node=issue_node_id(ISSUE),
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )

    registration = _register(merger, tmp_path)

    assert registration.claim_token is not None
    assert _binding(database)["revision"] == 2
    assert _events(database, BINDING_AUTO_RENEWED_EVENT) == []


def test_operator_renewal_after_the_automatic_one_is_an_idempotent_no_op(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    _stale_binding(database)
    assert _register(merger, tmp_path).claim_token is not None
    renewed = _binding(database)
    count = _event_count(database)

    # The operator's ``work-graph bind`` still carries revision 1: the
    # identical binding is returned untouched, never a revision 3.
    result = bind_node(
        database,
        node_id=NODE,
        execution_node=issue_node_id(ISSUE),
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )

    assert result == renewed
    assert _binding(database) == renewed
    assert _event_count(database) == count


def test_a_revision_that_moves_under_the_renewal_loses_the_cas_with_zero_writes(
    merger: CodexMerger,
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A concurrent renewal that lands between the stale read and the
    CAS: ``bind_node_in`` refuses "binding revision changed", the
    savepoint rolls back, no receipt is journaled and the wake holds."""

    stored_thread(database)
    _stale_binding(database)
    real_bind = graph_lifecycle.bind_node_in

    def racing_bind(connection: Any, **kwargs: Any) -> dict:
        connection.execute(
            "UPDATE work_node_bindings SET revision = revision + 1 WHERE node_id = ?",
            (NODE,),
        )
        return real_bind(connection, **kwargs)

    monkeypatch.setattr(graph_lifecycle, "bind_node_in", racing_bind)
    with database.transaction() as connection:
        outcome = renew_stale_binding_in(
            connection, node_id=NODE, now=NOW, trigger={"source": "race"}
        )
    assert outcome.renewed is False
    assert outcome.refusal == "bind_refused: binding revision changed"
    assert _events(database, BINDING_AUTO_RENEWED_EVENT) == []
    assert [p["revision"] for p in _events(database, "work_graph.binding_changed")] == [
        1
    ]
    assert _readiness(database).reason == STALE_BINDING_REASON


def _set_acceptance(database: Database, acceptance: str | None) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_nodes SET acceptance = ? WHERE node_id = ?",
            (acceptance, NODE),
        )


def test_committed_scope_text_unchanged_is_proven_and_renewed(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """Critique S2: a node carrying deliverable and acceptance text is
    renewed when the re-import changed only its claims -- the binding's
    committed claims text (journaled on its ``binding_changed`` event)
    lets :func:`scope_hash` prove every other field unchanged."""

    stored_thread(database)
    _stale_binding(
        database,
        bound={"deliverable": "ship the alias"},
        acceptance="alias resolves",
    )
    assert _binding(database)["revision"] == 1
    assert _readiness(database).reason == STALE_BINDING_REASON
    (committed,) = _events(database, "work_graph.binding_changed")
    assert json.loads(committed["scope_claims_json"]) == list(CLAIMS)

    registration = _register(merger, tmp_path)

    assert registration.claim_token is not None
    assert _binding(database)["revision"] == 2
    assert len(_events(database, BINDING_AUTO_RENEWED_EVENT)) == 1


def test_a_binding_made_before_the_journaled_claims_text_is_renewed(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """A binding made before INFRA-563 has no ``scope_claims_json`` on
    its ``binding_changed`` event (the live 1ALL-3025 revision 1): its
    committed claims are recovered from the binding's own snapshot in
    the node's stored spelling, so the renewal still proves it."""

    stored_thread(database)
    _stale_binding(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE events SET payload_json = json_remove(payload_json, "
            "'$.scope_claims_json') WHERE event_type = "
            "'work_graph.binding_changed'"
        )
    (committed,) = _events(database, "work_graph.binding_changed")
    assert "scope_claims_json" not in committed

    registration = _register(merger, tmp_path)

    assert registration.claim_token is not None
    assert _binding(database)["revision"] == 2
    assert len(_events(database, BINDING_AUTO_RENEWED_EVENT)) == 1


def test_cleared_acceptance_is_a_scope_change_and_holds(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """Critique S2: a re-import that CLEARED committed acceptance text is
    a real scope change, even though nothing is set any more."""

    stored_thread(database)
    _stale_binding(database, acceptance="alias resolves")
    _set_acceptance(database, None)
    before = _binding(database)
    count = _event_count(database)

    with database.transaction() as connection:
        outcome = renew_stale_binding_in(
            connection, node_id=NODE, now=NOW, trigger={"source": "test"}
        )
    assert (outcome.renewed, outcome.refusal) == (False, "scope_changed")
    assert _binding(database) == before
    assert _event_count(database) == count

    registration = _register(merger, tmp_path)
    assert registration.state == "graph_blocked"
    assert _binding(database) == before
    assert _events(database, BINDING_AUTO_RENEWED_EVENT) == []


def test_release_renewal_records_the_harness_as_the_resolving_actor(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """Critique S1: the graph_blocked decision the automatic renewal
    cures is recorded as answered by the harness, never the operator."""

    from tests.test_coordinator_actions import seed_cell

    stored_thread(database)
    _stale_binding(database)
    seed_cell(database, project_key=PROJECT, session_id=SESSION_ID)
    events = EventStore(database)
    decisions = OperatorDecisions(database, now=lambda: NOW)
    decision_id = request_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=LeadTerminalWakes(
            database=database, events=events, now=lambda: NOW
        ),
        events=events,
        request=CoordinatorActionRequest(
            project_key=PROJECT,
            issue_id=ISSUE,
            requesting_role="merger",
            cell_id="cell-1",
            session_id=str(SESSION_ID),
            blocker_code="graph_blocked",
            detail=STALE_BINDING_REASON,
            work_ref=EVENT,
            suggested_next_action="resolve graph_blocked",
        ),
    ).decision_id
    event = _wake(
        tmp_path / "wake-manifests",
        event_id=EVENT,
        issue_id=ISSUE,
        branch="feature/eng-563",
    )

    assert merger.renew_stale_review_bindings(PROJECT, event, source="release")

    row = database.execute(
        "SELECT status, actor FROM operator_decisions WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert (row["status"], row["actor"]) == ("approved", "harness")
    resolved = database.execute(
        "SELECT actor FROM events WHERE event_type = "
        "'coordinator_action.resolved' AND aggregate_id = ?",
        (decision_id,),
    ).fetchall()
    assert [r["actor"] for r in resolved] == ["harness"]


def test_no_renewal_while_the_system_hold_is_set(
    merger: CodexMerger,
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique N3: the renewal helper every caller shares (``admit_wake``
    included) refuses to renew while the durable system hold is set."""

    import hermes_orchestrator.codex_merger as codex_merger_module

    stored_thread(database)
    _stale_binding(database)
    before = _binding(database)
    monkeypatch.setattr(
        codex_merger_module,
        "_durable_system_hold",
        lambda connection: "system is off (intent off): test",
    )
    event = _wake(
        tmp_path / "wake-manifests",
        event_id=EVENT,
        issue_id=ISSUE,
        branch="feature/eng-563",
    )
    count = _event_count(database)

    assert not merger.renew_stale_review_bindings(PROJECT, event, source="release")
    assert _binding(database) == before
    assert _event_count(database) == count


def test_scope_changed_refusal_reaches_explain_as_the_exact_bind_command(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """Correction e8be1591 packet 3: a scope_changed stale binding's
    graph_blocked event carries the renewal refusal, and ``explain issue``
    prints the exact ``work-graph bind`` at the binding's CURRENT revision
    -- a command that parses against the real CLI."""

    import shlex

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.command_names import CLI_LAUNCHER
    from hermes_orchestrator.explain import explain_issue, render_issue

    stored_thread(database)
    _stale_binding(database, deliverable="a different deliverable")
    # Move the binding past revision 1 first, so the command must name
    # the current revision, not the first one.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_node_bindings SET revision = 4 WHERE node_id = ?", (NODE,)
        )

    assert _register(merger, tmp_path).state == "graph_blocked"
    [blocked] = _events(database, MERGER_GRAPH_BLOCKED_EVENT)
    assert blocked["reason"] == STALE_BINDING_REASON
    assert blocked["auto_renewal"] == {
        "node_id": NODE,
        "refusal": "scope_changed",
        "revision": 4,
    }

    completion = _binding(database)["completion_json"]
    command = (
        f"{CLI_LAUNCHER} graph bind --node-id {NODE} "
        f"--execution-node issue:{ISSUE} --completion {shlex.quote(completion)} "
        "--expected-revision 4"
    )
    explanation = explain_issue(database, ISSUE, now=NOW, slot_limit=4)
    [binding] = explanation.facts.stale_bindings
    assert (binding.node_id, binding.revision, binding.refusal) == (
        NODE,
        4,
        "scope_changed",
    )
    assert binding.command == command
    assert command in explanation.next.reason
    assert "auto-renewal refused: scope_changed" in explanation.next.reason
    text = render_issue(explanation)
    assert command in text
    # Coordinator-only, like every re-scoping decision; never offered as
    # an agent's next command.
    assert explanation.next.command is None or command != explanation.next.command
    words = shlex.split(command)
    parsed = cli_module._parser().parse_args(words[1:])
    assert (parsed.node_id, parsed.execution_node, parsed.expected_revision) == (
        NODE,
        f"issue:{ISSUE}",
        4,
    )
    assert json.loads(parsed.completion) == json.loads(completion)
