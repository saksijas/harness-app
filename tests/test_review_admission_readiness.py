"""Review admission readiness (INFRA-339).

Review is an executable part of the project dependency graph: its
prerequisites determine when a review may START, rechecked durably in
the SAME transaction that claims (:meth:`CodexMerger.register_wake`) or
adopts (:meth:`CodexMerger.admit_wake`) the wake -- never a second
scheduler, always the existing ``project_work_graph.build_graph``
snapshot via the new ``project_work_graph.review_readiness`` predicate.

Fixtures/helpers are reused from :mod:`tests.test_codex_merger`
(``database``, ``rpc``, ``merger``, ``stored_thread``, ``_Clock``,
``_merger_with_clock``) and :mod:`tests.test_project_work_graph``
(``NOW``, ``PROJECT``, ``seed_issue``, ``seed_packet``) -- the same
cross-module fixture-reuse pattern already used throughout this suite
(e.g. ``tests/test_graph_claims_capacity.py``).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.codex_merger import MERGER_GRAPH_BLOCKED_EVENT, CodexMerger
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    WakeEvent,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    issue_node_id,
    roadmap_node_id,
)
from hermes_orchestrator.system_winddown import advance_wind_down, request_wind_down
from tests.test_codex_merger import (
    FakeRpc,
    _Clock,
    _merger_with_clock,
    database,
    merger,
    rpc,
    stored_thread,
)
from tests.test_project_work_graph import NOW, PROJECT, seed_issue, seed_packet

# Silence "imported but unused" for fixtures pulled in only so pytest can
# resolve them by name in this module's test signatures.
__all__ = ["database", "merger", "rpc"]

ISSUE = "ENG-9"


def _wake(
    root: Path,
    *,
    event_id: str = "evt-1",
    issue_id: str = ISSUE,
    candidate_sha: str = "1" * 40,
    branch: str = "feature/eng-9",
) -> WakeEvent:
    """A manifest-backed wake event, parametrized the way
    ``tests.test_codex_merger.wake_fixture`` is not -- this module needs
    more than one concurrent issue/candidate identity (INFRA-221's
    queue, INFRA-339's per-issue readiness)."""

    root.mkdir(exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha="2" * 40,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-27T12:00:00+00:00",
    )
    path = root / f"{event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha=candidate_sha)
    return wake_event_for(manifest, path)


def _snapshot(event: WakeEvent, root: Path) -> Any:
    return read_manifest_snapshot(
        Path(event.manifest_path), root=root, expected_digest=event.manifest_digest
    )


def _bind_blocking_alias(
    database: Database, *, issue_id: str = ISSUE
) -> tuple[WorkGraphStore, str, str]:
    """Bind one roadmap alias to ``issue_id``'s execution node with an
    edge from a prerequisite roadmap node that is not yet done.

    The alias's own ``parked_reason`` becomes ``"waiting on <prereq>"``
    -- INFRA-339's correction to ``build_graph``'s binding-group
    finalization keeps this visible even while the executor already
    occupies its lane (``in_development``/``review``), where it would
    otherwise be masked to the generic "execution is running"/"in
    review" text. Returns ``(store, alias_id, prereq_id)`` so a caller
    can release the block later with ``store.set_state(prereq_id,
    "done")``.
    """

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    prereq_id = roadmap_node_id(f"{issue_id}-prereq")
    alias_id = roadmap_node_id(f"{issue_id}-alias")
    store.upsert_node(node_id=prereq_id, project_key=PROJECT, title="Prereq")
    store.upsert_node(
        node_id=alias_id, project_key=PROJECT, title="Alias", issue_id=issue_id
    )
    store.upsert_edge(from_node=prereq_id, to_node=alias_id, project_key=PROJECT)
    bind_node(
        database,
        node_id=alias_id,
        execution_node=issue_node_id(issue_id),
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    return store, alias_id, prereq_id


def _graph_blocked_events(database: Database) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (MERGER_GRAPH_BLOCKED_EVENT,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _wake_row(database: Database, event_id: str = "evt-1") -> Any:
    return database.execute(
        "SELECT state, claim_token, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (event_id,),
    ).fetchone()


# --- (a)/(b): register_wake claims the wake -- reevaluated fresh each time ---


def test_register_wake_refuses_with_zero_writes_while_blocked_on_a_prerequisite(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    _store, alias_id, prereq_id = _bind_blocking_alias(database)
    root = tmp_path / "wake-manifests"
    event = _wake(root)
    snapshot = _snapshot(event, root)

    before_wakes = int(database.scalar("SELECT count(*) FROM wake_deliveries"))
    before_channels = database.execute(
        "SELECT thread_id, generation, state FROM reviewer_channels"
    ).fetchall()

    registration = merger.register_wake("demo", event, manifest=snapshot)

    assert registration.state == "graph_blocked"
    assert registration.claim_token is None
    row = _wake_row(database)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert row["thread_id"] is None
    assert row["generation"] is None
    # The only durable write beyond the ordinary registration insert (and
    # the heartbeat arm, which every registration performs) is the one
    # deduplicated journal event -- no claim, no delivery.
    assert (
        int(database.scalar("SELECT count(*) FROM wake_deliveries")) == before_wakes + 1
    )
    after_channels = database.execute(
        "SELECT thread_id, generation, state FROM reviewer_channels"
    ).fetchall()
    assert [tuple(r) for r in after_channels] == [tuple(r) for r in before_channels]

    events = _graph_blocked_events(database)
    assert len(events) == 1
    assert events[0]["project_key"] == "demo"
    assert events[0]["issue_id"] == ISSUE
    assert events[0]["reason"] == f"waiting on {prereq_id}"
    assert events[0]["node_id"] == alias_id

    # Repeating the exact same refusal never journals a duplicate.
    registration_again = merger.register_wake("demo", event, manifest=snapshot)
    assert registration_again.state == "graph_blocked"
    assert registration_again.claim_token is None
    assert _graph_blocked_events(database) == events
    row_again = _wake_row(database)
    assert row_again["state"] == "pending"
    assert row_again["claim_token"] is None
    assert (
        int(database.scalar("SELECT count(*) FROM wake_deliveries")) == before_wakes + 1
    )


def test_register_wake_claims_normally_once_the_prerequisite_is_done(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    store, _alias_id, prereq_id = _bind_blocking_alias(database)
    store.set_state(prereq_id, "done")
    root = tmp_path / "wake-manifests"
    event = _wake(root)
    snapshot = _snapshot(event, root)

    registration = merger.register_wake("demo", event, manifest=snapshot)

    assert registration.state == "pending"
    assert registration.claim_token is not None
    row = _wake_row(database)
    assert row["state"] == "claimed"
    assert row["claim_token"] == registration.claim_token
    assert _graph_blocked_events(database) == []


# --- (c): admit_wake's own re-check on the adopt step -----------------------


def test_admit_wake_refuses_with_zero_writes_while_blocked_then_admits_once_released(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    root = tmp_path / "wake-manifests"
    event = _wake(root)
    snapshot = _snapshot(event, root)

    registration = merger.register_wake("demo", event, manifest=snapshot)
    assert registration.claim_token is not None
    assert merger.record_wake_delivery_success(
        "demo",
        thread_id="thr_stored",
        generation=1,
        event_id=event.event_id,
        claim_token=registration.claim_token,
    )
    assert _wake_row(database)["state"] == "delivered"

    # A prerequisite regresses in the window between delivery and
    # admission (e.g. a scope edit, or a new dependency arrives).
    store, alias_id, prereq_id = _bind_blocking_alias(database)

    admitted_before = int(
        database.scalar("SELECT count(*) FROM wake_deliveries WHERE state = 'admitted'")
    )
    ok = merger.admit_wake(
        "demo", event, thread_id="thr_stored", generation=1, manifest=snapshot
    )

    assert ok is False
    row = _wake_row(database)
    assert row["state"] == "delivered"
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM wake_deliveries WHERE state = 'admitted'"
            )
        )
        == admitted_before
    )
    events = _graph_blocked_events(database)
    assert len(events) == 1
    assert events[0]["issue_id"] == ISSUE
    assert events[0]["reason"] == f"waiting on {prereq_id}"
    assert events[0]["node_id"] == alias_id

    # Retried while still blocked journals nothing further.
    ok_again = merger.admit_wake(
        "demo", event, thread_id="thr_stored", generation=1, manifest=snapshot
    )
    assert ok_again is False
    assert _graph_blocked_events(database) == events
    assert _wake_row(database)["state"] == "delivered"

    # Once the prerequisite is done, the SAME delivered wake admits.
    store.set_state(prereq_id, "done")
    ok_released = merger.admit_wake(
        "demo", event, thread_id="thr_stored", generation=1, manifest=snapshot
    )

    assert ok_released is True
    assert _wake_row(database)["state"] == "admitted"
    # No new graph-blocked event for the successful admission.
    assert _graph_blocked_events(database) == events


# --- (d): the durable system hold still takes precedence --------------------


def test_system_hold_takes_precedence_over_graph_blocked(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    _bind_blocking_alias(database)
    root = tmp_path / "wake-manifests"
    event = _wake(root)
    snapshot = _snapshot(event, root)

    events_store = EventStore(database)
    request_wind_down(
        database, events=events_store, actor="operator", reason="infra-339 test"
    )
    state = advance_wind_down(database, events=events_store)
    assert state.intent == "off"
    assert state.phase == "off"

    registration = merger.register_wake("demo", event, manifest=snapshot)

    assert registration.state == "system_held"
    row = _wake_row(database)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    # The graph readiness check never even runs while the more
    # fundamental system hold refuses first -- no graph-blocked event.
    assert _graph_blocked_events(database) == []


# --- (e): a held reviewer still yields "queued" when readiness is fine ------


def test_queued_outcome_still_applies_when_readiness_is_fine(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    seed_issue(database, "ENG-11", state="review")
    root = tmp_path / "wake-manifests"
    first = _wake(root, event_id="evt-1", issue_id=ISSUE, candidate_sha="1" * 40)
    second = _wake(
        root,
        event_id="evt-2",
        issue_id="ENG-11",
        candidate_sha="3" * 40,
        branch="feature/eng-11",
    )

    first_registration = merger.register_wake(
        "demo", first, manifest=_snapshot(first, root)
    )
    assert first_registration.claim_token is not None
    assert merger.record_wake_delivery_success(
        "demo",
        thread_id="thr_stored",
        generation=1,
        event_id=first.event_id,
        claim_token=first_registration.claim_token,
    )
    assert _wake_row(database, "evt-1")["state"] == "delivered"

    second_registration = merger.register_wake(
        "demo", second, manifest=_snapshot(second, root)
    )

    assert second_registration.state == "queued"
    assert second_registration.claim_token is None
    row = _wake_row(database, "evt-2")
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    assert _graph_blocked_events(database) == []


# --- (f): no bound alias at all -- gated purely by execution identity -------


def test_no_bound_alias_permits_active_execution_and_blocks_inactive_execution(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    root = tmp_path / "wake-manifests"
    event = _wake(root)

    registration = merger.register_wake("demo", event, manifest=_snapshot(event, root))
    assert registration.state == "pending"
    assert registration.claim_token is not None

    seed_issue(database, "ENG-11", state="done")
    second = _wake(
        root,
        event_id="evt-2",
        issue_id="ENG-11",
        candidate_sha="3" * 40,
        branch="feature/eng-11",
    )
    second_registration = merger.register_wake(
        "demo", second, manifest=_snapshot(second, root)
    )

    assert second_registration.state == "graph_blocked"
    row = _wake_row(database, "evt-2")
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    events = _graph_blocked_events(database)
    assert events[-1]["issue_id"] == "ENG-11"
    assert events[-1]["reason"] == "issue_terminal"
    assert events[-1]["node_id"] == issue_node_id("ENG-11")


# --- (g): capacity/claim reasons on a bound alias never block --------------


def test_a_resource_claim_conflict_on_a_bound_alias_never_blocks_registration(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    seed_packet(
        database,
        "conflict-packet",
        issue_id=ISSUE,
        state="reserved",
        allowed_files=["src/shared.py"],
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    alias_id = roadmap_node_id(f"{ISSUE}-conflict-alias")
    store.upsert_node(
        node_id=alias_id,
        project_key=PROJECT,
        title="Conflicting alias",
        issue_id=ISSUE,
        claims=("file:src/shared.py",),
    )
    bind_node(
        database,
        node_id=alias_id,
        execution_node=issue_node_id(ISSUE),
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )
    root = tmp_path / "wake-manifests"
    event = _wake(root)

    registration = merger.register_wake("demo", event, manifest=_snapshot(event, root))

    assert registration.state == "pending"
    assert registration.claim_token is not None
    assert _graph_blocked_events(database) == []


# --- (h): an expired claim's reclaim re-evaluates readiness fresh -----------


def test_expired_claim_reevaluates_readiness_on_reclaim_and_delivers_exactly_once(
    rpc: FakeRpc, database: Database, tmp_path: Path
) -> None:
    stored_thread(database)
    seed_issue(database, ISSUE, state="review")
    clock = _Clock(datetime(2026, 8, 27, tzinfo=UTC))
    merger = _merger_with_clock(rpc, database, clock, lease_seconds=60.0)
    root = tmp_path / "wake-manifests"
    event = _wake(root)
    snapshot = _snapshot(event, root)

    first = merger.register_wake("demo", event, manifest=snapshot)
    assert first.claim_token is not None
    abandoned_token = first.claim_token

    # A prerequisite regresses while the claim is outstanding, and the
    # claim's lease lapses before anything was ever delivered.
    store, alias_id, prereq_id = _bind_blocking_alias(database)
    clock.advance(61)

    blocked = merger.register_wake("demo", event, manifest=snapshot)

    assert blocked.state == "graph_blocked"
    row = _wake_row(database)
    assert row["state"] == "pending"
    assert row["claim_token"] is None
    events = _graph_blocked_events(database)
    assert len(events) == 1
    assert events[0]["node_id"] == alias_id

    # The abandoned claim's token was already invalidated by the reap --
    # it can never complete, blocked or not.
    assert (
        merger.record_wake_delivery_success(
            "demo",
            thread_id="thr_stored",
            generation=1,
            event_id=event.event_id,
            claim_token=abandoned_token,
        )
        is False
    )

    # Once released, the SAME wake claims exactly once, with a fresh
    # token -- readiness was re-evaluated fresh on this reclaim, not
    # cached from the original (now-abandoned) claim attempt.
    store.set_state(prereq_id, "done")
    released = merger.register_wake("demo", event, manifest=snapshot)

    assert released.claim_token is not None
    assert released.claim_token != abandoned_token
    row_after = _wake_row(database)
    assert row_after["state"] == "claimed"
    assert row_after["claim_token"] == released.claim_token
    assert _graph_blocked_events(database) == events
