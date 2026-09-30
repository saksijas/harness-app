"""Graph authority, restart repair, and exact-evidence completion regressions."""

import json
import os
import shutil
import sqlite3
import subprocess
import threading
import uuid
from datetime import timedelta
from pathlib import Path

import pytest

from hermes_orchestrator import graph_lifecycle
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import (
    _HOT_PATH_BACKFILL_BATCH,
    NON_TERMINAL_PACKET_STATES,
    BindingClaimOverlap,
    ResourceTransferRefused,
    WorktreeClaimResolver,
    WorktreeIdentity,
    WorktreeIdentityUnprovable,
    backfill_worktree_identities,
    backfill_worktree_identities_in,
    bind_node,
    bind_node_in,
    claims_worktree_pending,
    complete_bound_node_in,
    compute_git_worktree_identity,
    compute_worktree_identity,
    drift_report,
    format_issue_worktree_identity,
    format_legacy_worktree_identity,
    format_phys_worktree_identity,
    parse_worktree_identity,
    repair_worktree_identities,
    scope_hash,
    tick,
    transfer_resources,
    transfer_resources_in,
    worktree_identities_equal,
)
from hermes_orchestrator.packet_admission import reservation_guard_in
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_custody import ReviewCustodyActive
from hermes_orchestrator.scheduler import select_dispatch, selected_issue_ids
from hermes_orchestrator.subagent_packets import PacketRefused, SubagentPackets
from hermes_orchestrator.worktrees import (
    WorktreeIdentityUnprovableRefusal,
    WorktreeLeaseInput,
    WorktreeLeases,
)
from tests.test_project_work_graph import (
    AUTO_IDENTITY,
    NOW,
    PROJECT,
    seed_cell,
    seed_issue,
    seed_packet,
    seed_started_execution,
    text_worktree_identity,
)


def seed_lease(
    database,
    *,
    issue_id,
    path,
    project_key=PROJECT,
    state="leased",
    worktree_identity=AUTO_IDENTITY,
):
    """A ``worktree_leases`` row with a CALLER-CHOSEN ``path`` (unlike
    ``tests.test_project_work_graph.seed_lease``, which is fixed to
    ``/repo/lane``). ``worktree_identity`` (INFRA-371 correction
    db630835): ``AUTO_IDENTITY`` derives the stored typed identity from
    the path text (``text_worktree_identity``), an explicit string is
    stored verbatim, ``None`` seeds a PRE-CORRECTION row for the
    compatibility backfill."""

    if worktree_identity == AUTO_IDENTITY:
        worktree_identity = text_worktree_identity(str(path))
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, worktree_identity) "
            "VALUES (?, ?, ?, ?, ?, 'feature/x', 'origin', ?, ?, ?, ?)",
            (
                f"lease-{issue_id}",
                project_key,
                issue_id,
                str(Path(path).parent),
                str(path),
                state,
                NOW.isoformat(),
                NOW.isoformat(),
                worktree_identity,
            ),
        )


def _linked_worktree(repo: Path, path: Path, branch: str) -> Path:
    """A real ``git worktree add`` checkout of ``repo`` (see
    ``_init_repo`` below) at ``path`` -- what the production write
    boundary computes a ``wt:phys:`` identity from."""

    _run_git(("worktree", "add", "-q", str(path), "-b", branch), repo)
    return path


def _production_packet(database, *, issue_id: str, worktree: str):
    """Plan one packet through the PRODUCTION ``SubagentPackets.create``
    write boundary -- the real ``compute_git_worktree_identity`` seam,
    never a test double -- at ``worktree``."""

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    return packets.create(
        issue_id=issue_id,
        project_key=PROJECT,
        cell_id="cell-1",
        session_id="session-1",
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree=worktree,
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )


def _set_packet_state(database, packet_id: str, state: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE subagent_packets SET state=? WHERE packet_id=?",
            (state, packet_id),
        )


@pytest.fixture
def database(tmp_path):
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def seed(database, *, policy="manual", node="roadmap:slice", issue="INFRA-1"):
    if (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id=?", (issue,)
        ).fetchone()
        is None
    ):
        seed_issue(database, issue, state="queued")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=node, project_key=PROJECT, title="Authoring", issue_id=issue
    )
    completion = {"kind": policy}
    if policy == "review_merged":
        database.execute(
            "INSERT OR IGNORE INTO reviews "
            "(review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, "
            "reviewed_sha, state, created_at, updated_at) VALUES "
            "('review-1', ?, ?, 'wake-1', 'repo', 'branch', 1, "
            "'sha-1', 'approved', ?, ?)",
            (PROJECT, issue, NOW.isoformat(), NOW.isoformat()),
        )
        completion.update(review_id="review-1", reviewed_sha="sha-1")
    bind_node(
        database,
        node_id=node,
        execution_node=f"issue:{issue}",
        completion=completion,
        expected_revision=0,
        now=NOW,
    )
    return store


def merge(database):
    with database.transaction() as connection:
        connection.execute("UPDATE reviews SET state='merged', merge_sha='merge-1'")
        EventStore(database).append(
            connection,
            EventInput(
                event_type="review.merged",
                aggregate_type="review",
                aggregate_id="review-1",
                payload={},
            ),
        )


def test_typed_roadmap_dispatch_and_all_alias_prerequisites(database):
    store = seed(database)
    seed(database, node="roadmap:alias")
    store.upsert_node(node_id="roadmap:prereq", project_key=PROJECT, title="Prereq")
    store.upsert_edge(
        from_node="roadmap:prereq", to_node="roadmap:alias", project_key=PROJECT
    )
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    assert not selected_issue_ids(graph, select_dispatch(graph))
    store.set_state("roadmap:prereq", "done")
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    selection = select_dispatch(graph)
    assert selection.selected == ("roadmap:alias",)
    assert selected_issue_ids(graph, selection) == {"INFRA-1"}
    assert "issue:INFRA-1" not in graph.eligible


def test_exact_review_repair_survives_restart_and_replay(database):
    seed(database, policy="review_merged")
    assert not drift_report(database, project_key=PROJECT)[0]["drift"]
    merge(database)
    assert drift_report(database, project_key=PROJECT)[0]["drift"]
    # A second handle models restart; the work queue is durable.
    path = database.execute("PRAGMA database_list").fetchone()[2]
    reopened = Database.open(Path(path))
    try:
        result = tick(reopened, now=NOW)
        assert len(result) == 1
        assert result[0]["evidence"]["merge_sha"] == "merge-1"
        assert tick(reopened, now=NOW + timedelta(minutes=1)) == []
        assert (
            reopened.execute(
                "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
            ).fetchone()[0]
            == 1
        )
    finally:
        reopened.close()


def test_periodic_repair_without_event_and_bounded_batches(database):
    seed(database, policy="review_merged")
    seed(database, policy="review_merged", node="roadmap:second")
    tick(database, now=NOW)
    database.execute("UPDATE reviews SET state='merged', merge_sha='merge-1'")
    assert tick(database, now=NOW + timedelta(seconds=30)) == []
    assert len(tick(database, now=NOW + timedelta(seconds=61), limit=1)) == 1
    assert len(tick(database, now=NOW + timedelta(seconds=62), limit=1)) == 1


def test_wrong_sha_never_completes_and_scope_change_requires_rebind(database):
    store = seed(database, policy="review_merged")
    merge(database)
    database.execute("UPDATE reviews SET reviewed_sha='new-sha'")
    assert tick(database, now=NOW) == []
    database.execute("UPDATE reviews SET reviewed_sha='sha-1'")
    # A title-only rename is cosmetic, not a scope change (coordinator
    # correction: scope_hash excludes ``title``): dispatch and completion
    # authority survive it untouched, with no rebind demanded.
    store.upsert_node(
        node_id="roadmap:slice",
        project_key=PROJECT,
        issue_id="INFRA-1",
        title="Renamed but same deliverable",
    )
    assert (
        "scope changed" not in drift_report(database, project_key=PROJECT)[0]["reason"]
    )
    # A deliverable change IS a scope change: it invalidates the binding
    # and demands explicit renewal.
    store.upsert_node(
        node_id="roadmap:slice",
        project_key=PROJECT,
        issue_id="INFRA-1",
        title="Renamed but same deliverable",
        deliverable="a different deliverable",
    )
    assert tick(database, now=NOW + timedelta(minutes=1)) == []
    assert "scope changed" in drift_report(database, project_key=PROJECT)[0]["reason"]
    with pytest.raises(ValueError, match="revision changed"):
        bind_node(
            database,
            node_id="roadmap:slice",
            execution_node="issue:INFRA-1",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )


def test_manual_scope_and_cancelled_scope_never_auto_complete(database):
    store = seed(database, policy="review_merged")
    seed(database, node="roadmap:manual")
    store.set_state("roadmap:slice", "cancelled")
    merge(database)
    assert tick(database, now=NOW) == []
    assert (
        database.execute(
            "SELECT state FROM work_nodes WHERE node_id='roadmap:manual'"
        ).fetchone()[0]
        == "planned"
    )


def test_binding_rejects_unadmitted_cross_project_and_unsupported_executor(database):
    seed(database)
    for target in ("issue:unknown", "packet:unknown", "review:unknown"):
        with pytest.raises(ValueError):
            bind_node(
                database,
                node_id="roadmap:slice",
                execution_node=target,
                completion={"kind": "manual"},
                expected_revision=1,
                now=NOW,
            )


def test_same_transaction_completion_resolves_only_explicit_merged_scope(database):
    from hermes_orchestrator.completion_barrier import CompletionBarrier
    from hermes_orchestrator.lead_assignments import LeadAssignments
    from hermes_orchestrator.queue import QueueService
    from hermes_orchestrator.residual_dispositions import ResidualDispositionStore

    seed(database, policy="review_merged")
    # INFRA-349: a ``manual`` policy node is never a blocking residual at
    # all -- it always completes automatically the moment its issue
    # reaches done (``residual_completion._bound_node_auto_completes_
    # with_issue``). This regression is about ``reconcile_in``'s own
    # exactness (only the SPECIFIC binding whose evidence just proved
    # settles, never a blanket "some review merged" pass), so
    # ``roadmap:unrelated`` must still genuinely block on ITS OWN unmet
    # evidence -- a DIFFERENT, never-merged ``review_merged`` binding,
    # not the default ``manual`` policy ``seed()`` would otherwise give
    # it.
    database.execute(
        "INSERT INTO reviews "
        "(review_id, project_key, issue_id, event_id, repository, "
        "branch, pr_number, reviewed_sha, state, created_at, updated_at) "
        "VALUES ('review-2', ?, 'INFRA-1', 'wake-2', 'repo', 'branch-2', "
        "2, 'sha-2', 'approved', ?, ?)",
        (PROJECT, NOW.isoformat(), NOW.isoformat()),
    )
    unrelated_store = WorkGraphStore(
        database, events=EventStore(database), now=lambda: NOW
    )
    unrelated_store.upsert_node(
        node_id="roadmap:unrelated",
        project_key=PROJECT,
        title="Unrelated",
        issue_id="INFRA-1",
    )
    bind_node(
        database,
        node_id="roadmap:unrelated",
        execution_node="issue:INFRA-1",
        completion={
            "kind": "review_merged",
            "review_id": "review-2",
            "reviewed_sha": "sha-2",
        },
        expected_revision=0,
        now=NOW,
    )
    events = EventStore(database)
    dispositions = ResidualDispositionStore(
        database,
        events=events,
        queue=QueueService(database, events, registered_projects={PROJECT}),
        work_graph=WorkGraphStore(database, events=events),
        assignments=LeadAssignments(database, events=events),
    )
    barrier = CompletionBarrier(
        database, events=events, dispositions=dispositions, now=lambda: NOW
    )
    with database.transaction() as connection:
        # Only ``review-1`` (backing ``roadmap:slice``) merges here --
        # ``review-2`` (backing ``roadmap:unrelated``) deliberately never
        # does, so ``roadmap:unrelated`` keeps genuinely blocking on its
        # OWN unmet evidence.
        connection.execute(
            "UPDATE reviews SET state='merged', merge_sha='merge-1' "
            "WHERE review_id='review-1'"
        )
        verdict = barrier.check_in(connection, project_key=PROJECT, issue_id="INFRA-1")
        assert verdict.result == "scope_required"
        assert (
            connection.execute(
                "SELECT state FROM work_nodes WHERE node_id='roadmap:slice'"
            ).fetchone()[0]
            == "done"
        )
        assert (
            connection.execute(
                "SELECT state FROM work_nodes WHERE node_id='roadmap:unrelated'"
            ).fetchone()[0]
            == "planned"
        )


def test_evidence_completion_does_not_end_issue_execution(database):
    from hermes_orchestrator.project_work_graph import issue_execution_active

    seed(database, policy="review_merged")
    merge(database)
    tick(database, now=NOW)
    assert issue_execution_active(
        database, project_key=PROJECT, issue_id="INFRA-1"
    ).active


def _drift_completion_json(database, *, node_id="roadmap:slice", completion_json):
    """Corrupt an ESTABLISHED binding's ``completion_json`` in place by
    direct UPDATE, leaving ``revision`` and ``scope_hash`` untouched --
    the exact corruption shape Sol reproduced (INFRA-348, Sol correction
    3bf22222 packet 2): a fresh, valid ``bind_node`` composition, then a
    drift no supported binding path could itself produce."""

    with database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE work_node_bindings SET completion_json=? WHERE node_id=?",
            (completion_json, node_id),
        )
        assert cursor.rowcount == 1


def test_current_issue_binding_in_authorizes_manual_and_review_merged(database):
    """Sol correction 3bf22222, packet 2 (test 4): bindings created
    through the supported ``manual`` and exact ``review_merged``
    compositions remain valid authorities once
    ``current_issue_binding_in`` enforces the shared completion-policy
    validator."""

    from hermes_orchestrator.graph_lifecycle import current_issue_binding_in

    seed(database, policy="manual")
    manual_authority = current_issue_binding_in(
        database, project_key=PROJECT, issue_id="INFRA-1"
    )
    assert manual_authority.execution_node == "issue:INFRA-1"
    assert manual_authority.revision == 1
    assert manual_authority.scope_valid is True

    seed(database, policy="review_merged", node="roadmap:review", issue="INFRA-2")
    review_authority = current_issue_binding_in(
        database, project_key=PROJECT, issue_id="INFRA-2"
    )
    assert review_authority.execution_node == "issue:INFRA-2"
    assert review_authority.scope_valid is True


def test_current_issue_binding_in_refuses_parseable_but_invalid_completion_policy(
    database,
):
    """Sol correction 3bf22222, packet 2 (test 1): a ``completion_json``
    that PARSES as a JSON object but violates ``bind_node_in``'s own
    completion-policy invariant -- an unsupported ``kind``, extra/
    missing/empty ``review_merged`` fields, or a named review that does
    not match this exact project/issue/reviewed SHA -- must refuse
    exactly like unparsable JSON, never authorize coordinator
    provenance over a shape ``bind_node_in`` would itself have refused
    to ever write. Seeded by direct UPDATE after a valid bind (the
    exact corruption shape Sol reproduced)."""

    import json

    from hermes_orchestrator.graph_lifecycle import current_issue_binding_in

    seed(database, policy="review_merged")  # seeds review-1/sha-1 for INFRA-1
    for completion_json in (
        "{}",
        json.dumps({"kind": "bogus"}),
        json.dumps({"kind": "manual", "extra": "field"}),
        json.dumps({"kind": "review_merged"}),
        json.dumps(
            {"kind": "review_merged", "review_id": "", "reviewed_sha": "sha-1"}
        ),
        json.dumps(
            {
                "kind": "review_merged",
                "review_id": "review-1",
                "reviewed_sha": "sha-1",
                "extra": "field",
            }
        ),
        json.dumps(
            {
                "kind": "review_merged",
                "review_id": "review-1",
                "reviewed_sha": "a-different-sha",
            }
        ),
        json.dumps(
            {
                "kind": "review_merged",
                "review_id": "no-such-review",
                "reviewed_sha": "sha-1",
            }
        ),
    ):
        _drift_completion_json(database, completion_json=completion_json)
        with pytest.raises(ValueError, match="malformed"):
            current_issue_binding_in(database, project_key=PROJECT, issue_id="INFRA-1")


def test_validate_completion_policy_in_enforces_bind_node_ins_own_invariant(database):
    """Sol correction 3bf22222, packet 2: the extracted validator IS
    ``bind_node_in``'s invariant -- exercised directly here for both
    accepted and refused shapes, so ``current_issue_binding_in`` and
    ``bind_node_in`` can never drift into two different definitions of
    a valid graph binding."""

    from hermes_orchestrator.graph_lifecycle import validate_completion_policy_in

    seed(database, policy="review_merged")  # seeds review-1/sha-1 for INFRA-1

    # Accepted shapes -- unchanged for bind_node_in's own callers.
    validate_completion_policy_in(
        database, project_key=PROJECT, issue_id="INFRA-1", policy={"kind": "manual"}
    )
    validate_completion_policy_in(
        database,
        project_key=PROJECT,
        issue_id="INFRA-1",
        policy={
            "kind": "review_merged",
            "review_id": "review-1",
            "reviewed_sha": "sha-1",
        },
    )

    # Refused shapes -- unsupported kind, extra fields, missing fields,
    # and review identity mismatch alike.
    for policy in (
        {},
        {"kind": "bogus"},
        {"kind": "manual", "extra": "field"},
        {"kind": "review_merged"},
        {
            "kind": "review_merged",
            "review_id": "review-1",
            "reviewed_sha": "wrong-sha",
        },
        {
            "kind": "review_merged",
            "review_id": "no-such-review",
            "reviewed_sha": "sha-1",
        },
    ):
        with pytest.raises(ValueError):
            validate_completion_policy_in(
                database, project_key=PROJECT, issue_id="INFRA-1", policy=policy
            )


def test_bind_node_retry_rejects_identical_but_corrupted_policy(database):
    """Sol correction eeea1057 (packet 1, shared-validator regression):
    ``bind_node_in``'s identical-existing-binding early return (lines
    ~153-159) must never run ahead of the shared completion-policy
    validator. Seed a valid binding, corrupt its stored
    ``completion_json`` in place to a parseable-but-invalid shape (the
    exact corruption ``_drift_completion_json`` reproduces), then
    retry ``bind_node`` with that SAME (now-corrupted) policy dict: the
    retry must be rejected by ``validate_completion_policy_in``, never
    short-circuited back to the existing row untested."""

    import json

    seed(database, policy="manual")
    corrupted_manual = {"kind": "manual", "extra": "field"}
    _drift_completion_json(
        database,
        completion_json=json.dumps(
            corrupted_manual, sort_keys=True, separators=(",", ":")
        ),
    )
    with pytest.raises(ValueError, match="manual policy accepts only kind"):
        bind_node(
            database,
            node_id="roadmap:slice",
            execution_node="issue:INFRA-1",
            completion=corrupted_manual,
            expected_revision=1,
            now=NOW,
        )

    seed(
        database,
        policy="review_merged",
        node="roadmap:review-retry",
        issue="INFRA-2",
    )
    corrupted_review = {
        "kind": "review_merged",
        "review_id": "review-1",
        "reviewed_sha": "",
    }
    _drift_completion_json(
        database,
        node_id="roadmap:review-retry",
        completion_json=json.dumps(
            corrupted_review, sort_keys=True, separators=(",", ":")
        ),
    )
    with pytest.raises(ValueError, match="review_merged requires exact"):
        bind_node(
            database,
            node_id="roadmap:review-retry",
            execution_node="issue:INFRA-2",
            completion=corrupted_review,
            expected_revision=1,
            now=NOW,
        )


# --- complete_bound_node_in (INFRA-349) ------------------------------------


def test_complete_bound_node_in_completes_manual_policy_node(database):
    """A ``manual`` policy has always been "closed only by an explicit
    operator action elsewhere" -- the bound issue reaching done, on the
    SAME connection, IS that action now; no separate ``set-state`` is
    needed."""

    seed(database, policy="manual")
    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection,
            PROJECT,
            "INFRA-1",
            evidence="disposition:a4993fc1db4948ecabe3f8a0ab479518",
            now=NOW,
        )
    assert result == {"node_id": "roadmap:slice", "state": "done", "changed": True}
    row = database.execute(
        "SELECT state, parked_reason FROM work_nodes WHERE node_id='roadmap:slice'"
    ).fetchone()
    assert row["state"] == "done"
    assert row["parked_reason"] is None
    event = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.node_state' "
        "AND aggregate_id='roadmap:slice' ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    assert event is not None
    assert "a4993fc1db4948ecabe3f8a0ab479518" in event["payload_json"]


def test_complete_bound_node_in_clears_a_cancellation_record(database):
    """INFRA-609: a cancelled bound node its issue completes leaves
    ``cancelled`` for ``done`` -- and carries no cancellation record."""

    seed(database, policy="manual")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_nodes SET state = 'cancelled', "
            "cancel_reason = 'superseded', replaced_by = 'issue:INFRA-9', "
            "cancelled_at = ? WHERE node_id = 'roadmap:slice'",
            (NOW.isoformat(),),
        )
    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="issue done", now=NOW
        )
    assert result == {"node_id": "roadmap:slice", "state": "done", "changed": True}
    row = database.execute(
        "SELECT state, cancel_reason, replaced_by, cancelled_at FROM work_nodes "
        "WHERE node_id = 'roadmap:slice'"
    ).fetchone()
    assert tuple(row) == ("done", None, None, None)


def test_complete_bound_node_in_is_idempotent(database):
    seed(database, policy="manual")
    with database.transaction() as connection:
        complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="ev-1", now=NOW
        )
    events_before = database.scalar(
        "SELECT count(*) FROM events WHERE event_type='work_graph.node_state'"
    )
    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="ev-2", now=NOW
        )
    assert result == {"node_id": "roadmap:slice", "state": "done", "changed": False}
    events_after = database.scalar(
        "SELECT count(*) FROM events WHERE event_type='work_graph.node_state'"
    )
    assert events_after == events_before


def test_complete_bound_node_in_returns_none_when_issue_has_no_bound_node(database):
    seed_issue(database, "INFRA-9", state="queued")
    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection, PROJECT, "INFRA-9", evidence="ev-1", now=NOW
        )
    assert result is None


def test_complete_bound_node_in_completes_review_merged_node_when_proof_present(
    database,
):
    seed(database, policy="review_merged")
    merge(database)
    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="merge-1", now=NOW
        )
    assert result == {"node_id": "roadmap:slice", "state": "done", "changed": True}
    event = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.node_state' "
        "AND aggregate_id='roadmap:slice' ORDER BY sequence DESC LIMIT 1"
    ).fetchone()
    assert event is not None
    assert "merge-1" in event["payload_json"]
    assert "review-1" in event["payload_json"]


def test_complete_bound_node_in_defers_review_merged_node_when_proof_absent(database):
    """The issue reaching done through an UNRELATED path (e.g. a residual
    disposition) is never, by itself, proof that the bound
    ``review_merged`` review actually merged -- the node stays planned
    and a diagnostic event records why, replayed at most once."""

    seed(database, policy="review_merged")
    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="disposition:obsolete-1", now=NOW
        )
    assert result == {"node_id": "roadmap:slice", "state": "planned", "changed": False}
    assert (
        database.execute(
            "SELECT state FROM work_nodes WHERE node_id='roadmap:slice'"
        ).fetchone()["state"]
        == "planned"
    )
    deferred = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='work_graph.completion_deferred' "
        "AND aggregate_id='roadmap:slice'"
    ).fetchone()[0]
    assert deferred == 1

    # A second attempt for the identical reason never re-appends.
    with database.transaction() as connection:
        complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="disposition:obsolete-2", now=NOW
        )
    deferred_after = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='work_graph.completion_deferred' "
        "AND aggregate_id='roadmap:slice'"
    ).fetchone()[0]
    assert deferred_after == 1



def test_tick_backfills_missing_packet_parent_edges_once(tmp_path):
    """INFRA-349 vertical A: the repair tick inserts the ``kind='parent'``
    edge for a packet row that predates ``create`` writing it, exactly
    once, on the existing reconcile cadence -- a repeat tick is a no-op."""

    from datetime import UTC, datetime

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.graph_lifecycle import tick

    database = Database.open(tmp_path / "state.db")
    try:
        stamp = "2026-09-15T20:00:00+00:00"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state, admitted_at, updated_at) VALUES ('ENG-1', 'demo', 1, "
                "'in_development', ?, ?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "created_at, updated_at) VALUES ('p1', 'ENG-1', 'demo', 'c', "
                "'s', 1, 'sonnet', 'medium', '[\"a.py\"]', '/tmp/lane', '[]', "
                "'t', '[]', 'inv', 'note', 'planned', ?, ?)",
                (stamp, stamp),
            )
        now = datetime(2026, 9, 15, 20, 1, tzinfo=UTC)

        first = tick(database, now=now)
        assert {"repair": "packet_parent_edges", "inserted": 1} in first
        row = database.execute(
            "SELECT kind, project_key FROM work_edges WHERE from_node='packet:p1' "
            "AND to_node='issue:ENG-1'"
        ).fetchone()
        assert (row["kind"], row["project_key"]) == ("parent", "demo")

        second = tick(database, now=now)
        assert not any(r.get("repair") == "packet_parent_edges" for r in second)
        assert (
            database.scalar("SELECT count(*) FROM work_edges WHERE kind='parent'")
            == 1
        )
    finally:
        database.close()


def test_tick_backfills_parent_edge_even_when_endpoint_already_exists_as_prerequisite(
    tmp_path,
):
    """INFRA-349 (Sol correction 518079a3, packet 2), required test (2):
    ``graph_lifecycle.backfill_packet_parent_edges_in`` (driven here via
    ``tick``) must insert the parent edge even when a
    ``kind='prerequisite'`` row already exists for the IDENTICAL
    ``packet:p1 -> issue:ENG-1`` endpoint pair. Under the pre-0110
    ``(from_node, to_node)`` key, ``INSERT OR IGNORE`` would have
    treated that key as already-handled and silently dropped the
    parent fact forever; readiness derived from the prerequisite row
    must also stay exactly as it was."""

    from datetime import UTC, datetime

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.graph_lifecycle import tick
    from hermes_orchestrator.project_work_graph import build_graph

    database = Database.open(tmp_path / "state.db")
    try:
        stamp = "2026-09-15T20:00:00+00:00"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state, admitted_at, updated_at) VALUES ('ENG-1', 'demo', 1, "
                "'in_development', ?, ?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "created_at, updated_at) VALUES ('p1', 'ENG-1', 'demo', 'c', "
                "'s', 1, 'sonnet', 'medium', '[\"a.py\"]', '/tmp/lane', '[]', "
                "'t', '[]', 'inv', 'note', 'planned', ?, ?)",
                (stamp, stamp),
            )
            # A prerequisite row for the EXACT same endpoint pair the
            # parent backfill is about to write.
            connection.execute(
                "INSERT INTO work_edges(from_node, to_node, project_key, "
                "kind, created_at) VALUES ('packet:p1', 'issue:ENG-1', "
                "'demo', 'prerequisite', ?)",
                (stamp,),
            )
        now = datetime(2026, 9, 15, 20, 1, tzinfo=UTC)

        before_readiness = build_graph(database, "demo", now=now, slot_limit=6)
        issue_before = next(
            n for n in before_readiness.nodes if n.node_id == "issue:ENG-1"
        )
        assert issue_before.prerequisites == ("packet:p1",)

        result = tick(database, now=now)
        assert {"repair": "packet_parent_edges", "inserted": 1} in result

        rows = database.execute(
            "SELECT kind FROM work_edges WHERE from_node='packet:p1' "
            "AND to_node='issue:ENG-1' ORDER BY kind"
        ).fetchall()
        assert [str(r["kind"]) for r in rows] == ["parent", "prerequisite"]

        after_readiness = build_graph(database, "demo", now=now, slot_limit=6)
        packet_after = next(
            n
            for n in after_readiness.nodes
            if n.node_id == "packet:p1"
        )
        assert packet_after.parent_node_id == "issue:ENG-1"
        issue_after = next(
            n for n in after_readiness.nodes if n.node_id == "issue:ENG-1"
        )
        # Prerequisite readiness for INFRA-1 is completely unchanged by
        # the parent backfill running.
        assert issue_after.prerequisites == ("packet:p1",)
        assert issue_after.dependency_ready == issue_before.dependency_ready
    finally:
        database.close()


def test_tick_refuses_backfill_atomically_when_a_pair_is_foreign_owned_but_continues(
    tmp_path,
):
    """Sol correction 518079a3 (INFRA-349 packet 2 rework), required
    test (3): the GLOBAL repair tick must preflight the whole affected
    set -- across every project -- with the SAME shared ownership proof,
    and refuse the parent-edge backfill with ZERO insertions when any
    single pair is foreign-owned, reporting
    ``{"repair": "packet_parent_edges", "refused": "<reason>"}`` rather
    than raising out of ``tick`` -- the tick's OTHER repair work (the
    binding reconciliation sweep) must still run in the same call."""

    from datetime import UTC, datetime

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.graph_lifecycle import tick

    database = Database.open(tmp_path / "state.db")
    try:
        stamp = "2026-09-15T20:00:00+00:00"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state, admitted_at, updated_at) VALUES ('ENG-1', 'demo', 1, "
                "'in_development', ?, ?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "created_at, updated_at) VALUES ('p1', 'ENG-1', 'demo', 'c', "
                "'s', 1, 'sonnet', 'medium', '[\"a.py\"]', '/tmp/lane', '[]', "
                "'t', '[]', 'inv', 'note', 'planned', ?, ?)",
                (stamp, stamp),
            )
            # A different project already owns this EXACT endpoint pair
            # under a different kind -- the affected-set candidate
            # ``backfill_packet_parent_edges_in`` would otherwise write.
            connection.execute(
                "INSERT INTO work_edges(from_node, to_node, project_key, "
                "kind, created_at) VALUES ('packet:p1', 'issue:ENG-1', "
                "'other-project', 'prerequisite', ?)",
                (stamp,),
            )
        # A SEPARATE, unrelated bound roadmap node -- the tick's other
        # repair work -- so a refused parent-edge backfill can be proven
        # to not have aborted the rest of this same tick call.
        seed(database)
        before = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:p1'"
        ).fetchall()
        before_dump = [tuple(row) for row in before]
        now = datetime(2026, 9, 15, 20, 1, tzinfo=UTC)

        result = tick(database, now=now)

        refusals = [r for r in result if r.get("repair") == "packet_parent_edges"]
        assert len(refusals) == 1
        assert "other-project" in refusals[0]["refused"]
        assert "inserted" not in refusals[0]

        # Zero insertions -- the foreign row is byte-for-byte unchanged
        # and no ``kind='parent'`` row was ever written for this pair.
        after = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:p1'"
        ).fetchall()
        after_dump = [tuple(row) for row in after]
        assert after_dump == before_dump
        assert (
            database.scalar("SELECT count(*) FROM work_edges WHERE kind='parent'")
            == 0
        )

        # The tick's OTHER repair work still ran in the same call: the
        # unrelated bound-node reconciliation sweep visited and advanced
        # past ``roadmap:slice`` (a "manual" policy never itself drifts
        # to done, so it produces no reconcile result -- but its
        # ``checked_sequence`` moving, and the sweep's own
        # ``work_graph_repair`` row committing, prove the sweep ran
        # rather than being aborted by the refused parent-edge backfill).
        binding = database.execute(
            "SELECT checked_sequence FROM work_node_bindings "
            "WHERE node_id = 'roadmap:slice'"
        ).fetchone()
        assert binding is not None
        assert int(binding["checked_sequence"]) > 0
        repair_row = database.execute(
            "SELECT repaired_at FROM work_graph_repair WHERE singleton = 1"
        ).fetchone()
        assert repair_row is not None
        assert repair_row["repaired_at"] == now.isoformat()
    finally:
        database.close()


def test_tick_refuses_backfill_atomically_for_a_same_project_wrong_parent_but_continues(
    tmp_path,
):
    """Sol correction 69e54e2a (INFRA-349 packet 2, Important), required
    test (1): a SAME-project ``kind='parent'`` row already durably
    points ``packet:p1`` at the WRONG issue -- a shape
    ``assert_edge_pair_owner_in`` alone never catches (the expected
    pair, ``packet:p1 -> issue:ENG-1``, has no existing row). The
    global repair tick must refuse this atomically
    (``{"repair": "packet_parent_edges", "refused": ...}``, zero
    insertions) rather than reporting it backfilled, while the tick's
    OTHER repair work still runs in the same call."""

    from datetime import UTC, datetime

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.graph_lifecycle import tick

    database = Database.open(tmp_path / "state.db")
    try:
        stamp = "2026-09-15T20:00:00+00:00"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state, admitted_at, updated_at) VALUES ('ENG-1', 'demo', 1, "
                "'in_development', ?, ?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "created_at, updated_at) VALUES ('p1', 'ENG-1', 'demo', 'c', "
                "'s', 1, 'sonnet', 'medium', '[\"a.py\"]', '/tmp/lane', '[]', "
                "'t', '[]', 'inv', 'note', 'planned', ?, ?)",
                (stamp, stamp),
            )
            # Same project, wrong issue -- an orphan parent fact.
            connection.execute(
                "INSERT INTO work_edges(from_node, to_node, project_key, "
                "kind, created_at) VALUES ('packet:p1', 'issue:WRONG-ISSUE', "
                "'demo', 'parent', ?)",
                (stamp,),
            )
        seed(database)
        before = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:p1'"
        ).fetchall()
        before_dump = [tuple(row) for row in before]
        now = datetime(2026, 9, 15, 20, 1, tzinfo=UTC)

        result = tick(database, now=now)

        refusals = [r for r in result if r.get("repair") == "packet_parent_edges"]
        assert len(refusals) == 1
        assert "issue:WRONG-ISSUE" in refusals[0]["refused"]
        assert "inserted" not in refusals[0]

        after = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:p1'"
        ).fetchall()
        after_dump = [tuple(row) for row in after]
        assert after_dump == before_dump
        assert (
            database.scalar(
                "SELECT count(*) FROM work_edges WHERE kind='parent' "
                "AND to_node != 'issue:WRONG-ISSUE'"
            )
            == 0
        )

        # The tick's other repair work still ran.
        binding = database.execute(
            "SELECT checked_sequence FROM work_node_bindings "
            "WHERE node_id = 'roadmap:slice'"
        ).fetchone()
        assert binding is not None
        assert int(binding["checked_sequence"]) > 0
    finally:
        database.close()


def test_tick_refuses_backfill_atomically_for_a_foreign_owned_exact_parent_row(
    tmp_path,
):
    """Sol correction 819f87ec (packet 1, Important), required test
    (2): the GLOBAL affected-set query's ``NOT EXISTS`` previously
    matched an EXACT ``(from_node, to_node, kind='parent')`` row
    regardless of ``project_key`` -- a packet whose exact parent
    endpoint is durably owned by ANOTHER project was excluded from the
    candidate set entirely, so ``backfill_packet_parent_edges_in``
    returned 0 (nothing to do) and the tick reported no refusal at all,
    while the packet stayed permanently parentless in ITS OWN project's
    graph. The tick must now report a ``PacketParentConflict`` refusal
    for it -- zero insertions, the foreign row byte-for-byte unchanged
    -- and the tick's OTHER repair work still runs in the same call."""

    from datetime import UTC, datetime

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.graph_lifecycle import tick

    database = Database.open(tmp_path / "state.db")
    try:
        stamp = "2026-09-15T20:00:00+00:00"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state, admitted_at, updated_at) VALUES ('ENG-1', 'demo', 1, "
                "'in_development', ?, ?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "created_at, updated_at) VALUES ('p1', 'ENG-1', 'demo', 'c', "
                "'s', 1, 'sonnet', 'medium', '[\"a.py\"]', '/tmp/lane', '[]', "
                "'t', '[]', 'inv', 'note', 'planned', ?, ?)",
                (stamp, stamp),
            )
            # The EXACT (from_node, to_node, kind='parent') triple the
            # affected-set query looks for -- but owned by a different
            # project. Before this correction the ``NOT EXISTS`` never
            # checked ``project_key``, so this row alone made ``p1``
            # invisible to the whole repair.
            connection.execute(
                "INSERT INTO work_edges(from_node, to_node, project_key, "
                "kind, created_at) VALUES ('packet:p1', 'issue:ENG-1', "
                "'other-project', 'parent', ?)",
                (stamp,),
            )
        seed(database)
        before = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:p1'"
        ).fetchall()
        before_dump = [tuple(row) for row in before]
        now = datetime(2026, 9, 15, 20, 1, tzinfo=UTC)

        result = tick(database, now=now)

        refusals = [r for r in result if r.get("repair") == "packet_parent_edges"]
        assert len(refusals) == 1
        assert "other-project" in refusals[0]["refused"]
        assert "inserted" not in refusals[0]

        after = database.execute(
            "SELECT from_node, to_node, project_key, kind, created_at "
            "FROM work_edges WHERE from_node = 'packet:p1'"
        ).fetchall()
        after_dump = [tuple(row) for row in after]
        assert after_dump == before_dump
        assert (
            database.scalar(
                "SELECT count(*) FROM work_edges WHERE kind='parent' "
                "AND project_key = 'demo'"
            )
            == 0
        )

        # The tick's other repair work still ran in the same call.
        binding = database.execute(
            "SELECT checked_sequence FROM work_node_bindings "
            "WHERE node_id = 'roadmap:slice'"
        ).fetchone()
        assert binding is not None
        assert int(binding["checked_sequence"]) > 0

        # Never silently exposed as correctly parented in demo's own
        # graph.
        from hermes_orchestrator.project_work_graph import build_graph

        graph = build_graph(database, "demo", now=now, slot_limit=6)
        node = next(n for n in graph.nodes if n.node_id == "packet:p1")
        assert node.parent_node_id is None
    finally:
        database.close()


def test_tick_backfill_returns_the_actual_inserted_count_on_a_clean_replay(tmp_path):
    """Sol correction 69e54e2a (packet 2, Important), required test (3):
    the exact-parent replay -- a second tick after the first already
    inserted every missing parent edge -- must report the ACTUAL
    number of rows inserted, not a stale "candidates handled" count."""

    from datetime import UTC, datetime

    from hermes_orchestrator.db import Database
    from hermes_orchestrator.graph_lifecycle import tick

    database = Database.open(tmp_path / "state.db")
    try:
        stamp = "2026-09-15T20:00:00+00:00"
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues(issue_id, project_key, priority, "
                "state, admitted_at, updated_at) VALUES ('ENG-1', 'demo', 1, "
                "'in_development', ?, ?)",
                (stamp, stamp),
            )
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "created_at, updated_at) VALUES ('p1', 'ENG-1', 'demo', 'c', "
                "'s', 1, 'sonnet', 'medium', '[\"a.py\"]', '/tmp/lane', '[]', "
                "'t', '[]', 'inv', 'note', 'planned', ?, ?)",
                (stamp, stamp),
            )
        now = datetime(2026, 9, 15, 20, 1, tzinfo=UTC)

        first = tick(database, now=now)
        assert {"repair": "packet_parent_edges", "inserted": 1} in first

        second = tick(database, now=now)
        assert not any(r.get("repair") == "packet_parent_edges" for r in second)
        assert (
            database.scalar("SELECT count(*) FROM work_edges WHERE kind='parent'")
            == 1
        )
    finally:
        database.close()


# --- review-custody fence (INFRA-361) --------------------------------------


def seed_custody(
    database,
    *,
    issue="INFRA-1",
    event_id="evt-custody-1",
    candidate_sha="c" * 40,
    wake_state="delivered",
    verdict_state=None,
):
    """The exact durable custody facts the fence reads: a wake in a
    reviewer-holding state and, optionally, a still-``submitted``
    verdict for the same event/candidate."""

    stamp = NOW.isoformat()
    if wake_state is not None:
        database.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, created_at, "
            "updated_at) VALUES (?, ?, 'FABLE_READY', ?, ?, ?, ?, ?, ?, 1, 1, "
            "1, 1, 1, ?, 0, ?, ?)",
            (
                PROJECT,
                event_id,
                issue,
                candidate_sha,
                "b" * 40,
                f"feature/{issue.lower()}",
                f"/tmp/{event_id}.json",
                "d" * 64,
                wake_state,
                stamp,
                stamp,
            ),
        )
    if verdict_state is not None:
        database.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
            "candidate_sha, reviewed_thread_id, reviewed_generation, "
            "verdict_json, state, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'thr_legacy', 1, '{}', ?, ?, ?)",
            (
                event_id,
                PROJECT,
                issue,
                candidate_sha,
                verdict_state,
                stamp,
                stamp,
            ),
        )


def test_complete_bound_node_in_refuses_under_review_custody_with_zero_writes(
    database,
):
    """INFRA-361: the one shared completion helper every admitted-issue
    Done write composes refuses, on the caller's own connection, while
    the issue's current candidate is held by a delivered wake and an
    unsettled submitted verdict -- so the WHOLE Done transaction rolls
    back, node write included."""

    seed(database, policy="manual")
    seed_custody(database, wake_state="delivered", verdict_state="submitted")
    events_before = database.scalar("SELECT count(*) FROM events")

    with (
        pytest.raises(ReviewCustodyActive) as excinfo,
        database.transaction() as connection,
    ):
        complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="ev-1", now=NOW
        )

    assert excinfo.value.reason == "review_custody_active"
    assert excinfo.value.custody.event_id == "evt-custody-1"
    assert excinfo.value.custody.candidate_sha == "c" * 40
    assert excinfo.value.custody.wake_state == "delivered"
    assert excinfo.value.custody.verdict_state == "submitted"
    assert (
        database.scalar("SELECT state FROM work_nodes WHERE node_id='roadmap:slice'")
        == "planned"
    )
    assert database.scalar("SELECT count(*) FROM events") == events_before


def test_complete_bound_node_in_fences_an_issue_with_no_bound_node(database):
    """The fence runs BEFORE the bound-node lookup, so an issue that has
    no roadmap node at all is fenced exactly like one that has."""

    seed_issue(database, "INFRA-9", state="queued")
    seed_custody(database, issue="INFRA-9", event_id="evt-custody-9")
    with (
        pytest.raises(ReviewCustodyActive),
        database.transaction() as connection,
    ):
        complete_bound_node_in(
            connection, PROJECT, "INFRA-9", evidence="ev-1", now=NOW
        )


def test_complete_bound_node_in_exempts_the_verdicts_own_merged_settlement(database):
    """The ordinary approval path completes the issue while its own
    verdict is still ``submitted`` and its own wake still ``admitted``.
    A candidate whose OWN review is already durably merged at exactly
    that sha never fences its own settlement."""

    seed(database, policy="manual")
    seed_custody(
        database,
        event_id="evt-approved",
        wake_state="admitted",
        verdict_state="submitted",
    )
    stamp = NOW.isoformat()
    database.execute(
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
        "created_at, updated_at) VALUES (?, ?, 'INFRA-1', 'evt-approved', "
        "'o/r', 'feature/infra-1', 7, ?, 'merged', ?, ?, ?)",
        (
            f"review:{PROJECT}:evt-approved",
            PROJECT,
            "c" * 40,
            "m" * 40,
            stamp,
            stamp,
        ),
    )

    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="merged", now=NOW
        )

    assert result == {"node_id": "roadmap:slice", "state": "done", "changed": True}


def test_a_merged_review_for_another_candidate_never_excuses_this_custody(database):
    """The exemption is exact: a review merged for a DIFFERENT candidate
    of the same issue does not release this candidate's custody."""

    seed(database, policy="manual")
    seed_custody(database, event_id="evt-current", candidate_sha="c" * 40)
    stamp = NOW.isoformat()
    database.execute(
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
        "created_at, updated_at) VALUES (?, ?, 'INFRA-1', 'evt-current', "
        "'o/r', 'feature/infra-1', 7, ?, 'merged', ?, ?, ?)",
        (
            f"review:{PROJECT}:evt-current",
            PROJECT,
            "e" * 40,
            "m" * 40,
            stamp,
            stamp,
        ),
    )

    with (
        pytest.raises(ReviewCustodyActive),
        database.transaction() as connection,
    ):
        complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="ev-1", now=NOW
        )


def test_a_pending_or_completed_wake_never_holds_custody(database):
    """Only ``delivered``/``admitted`` hold the reviewer: a queued wake
    and a terminal one both leave completion free."""

    seed(database, policy="manual")
    seed_custody(database, event_id="evt-pending", wake_state="pending")
    seed_custody(
        database,
        event_id="evt-done",
        candidate_sha="f" * 40,
        wake_state="completed",
        verdict_state="settled",
    )

    with database.transaction() as connection:
        result = complete_bound_node_in(
            connection, PROJECT, "INFRA-1", evidence="ev-1", now=NOW
        )

    assert result == {"node_id": "roadmap:slice", "state": "done", "changed": True}


# --------------------------------------------------------------------------
# INFRA-368: transfer_resources_in / transfer_resources
#
# Fixtures below model the authentic incident shapes named in the brief:
# 1ALL-3357's binding retaining 15 held files while its own declared scope
# narrowed to 13 (the claim-retention union in ``bind_node_in`` -- Sol
# correction on 86fdbd2 -- keeping a resource no narrowing rebind alone can
# ever release), and 1ALL-3356's binding holding 8 files that genuinely
# overlap two of those 15 (``sizer-receipt.ts``/``sizer-receipt.test.ts``).
# --------------------------------------------------------------------------

SOURCE_ISSUE = "1ALL-3357"
SOURCE_NODE = "roadmap:pr2:1all-3357"
SIBLING_ISSUE = "1ALL-3356"
SIBLING_NODE = "roadmap:pr2:1all-3356"

# The 15 files 1ALL-3357's binding ends up HOLDING (the union-retained
# snapshot). Two are shared with 1ALL-3356's own 8 (see FILES_8 below).
FILES_15 = [
    "file:packages/loan/src/sizer-receipt.ts",
    "file:packages/loan/src/sizer-receipt.test.ts",
    "file:packages/loan/src/loan-offer-service.ts",
    "file:packages/loan/src/loan-offer-service.reprice-exact.test.ts",
    "file:packages/loan/src/loan-offer-service.fee-materialization-option.test.ts",
    "file:packages/loan/src/loan-service.ts",
    "file:packages/loan/src/loan-service.test.ts",
    "file:packages/loan/src/closing-costs-service.ts",
    "file:packages/loan/src/closing-costs-service.test.ts",
    "file:packages/loan/src/offer-versioning/build-authenticated-offer-successor.ts",
    "file:packages/loan/src/offer-versioning/"
    "build-authenticated-offer-successor.test.ts",
    "file:packages/loan/src/offer-versioning/mint-offer-child-version.ts",
    "file:packages/loan/src/offer-versioning/"
    "mint-offer-child-version.integration.test.ts",
    "file:apps/lender-portal/actions/add-bridge-quick-size-offers.ts",
    "file:apps/lender-portal/actions/add-bridge-quick-size-offers.test.ts",
]
assert len(FILES_15) == 15

# The narrower 13 the node's own DECLARED scope moved to -- everything in
# FILES_15 except the last two (dropped from scope, but still HELD).
FILES_13 = FILES_15[:-2]
assert len(FILES_13) == 13
NARROWED_AWAY = tuple(FILES_15[-2:])

# 1ALL-3356's own 8 held files, two of which (sizer-receipt.ts and its
# test) are the exact live overlap with 1ALL-3357's binding.
FILES_8 = [
    "file:packages/loan/src/sizer-receipt.ts",
    "file:packages/loan/src/sizer-receipt.test.ts",
    "file:packages/loan/src/fees/mark-quotes-stale.ts",
    "file:packages/loan/src/fees/mark-quotes-stale.test.ts",
    "file:packages/loan/src/fees/frozen-replay.test.ts",
    "file:packages/loan/src/sizer-runtime/run-sizer-with-bundle.ts",
    "file:packages/loan/src/sizer-runtime/run-sizer-with-bundle.test.ts",
    "file:packages/polysizer-config/src/contracts/receipt.ts",
]
assert len(FILES_8) == 8


def seed_binding(database, *, node, issue, claims, state="queued"):
    """Admit ``issue`` (if not already) and bind ``node`` to it holding
    exactly ``claims`` -- a node's FIRST bind never unions (``bind_node_
    in``'s union only fires on a RENEWAL of an EXISTING binding), so the
    binding's own ``claims_json`` starts out identical to what is passed
    here.
    """

    if (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id=?", (issue,)
        ).fetchone()
        is None
    ):
        seed_issue(database, issue, state=state)
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=node, project_key=PROJECT, title=issue, issue_id=issue, claims=claims
    )
    return bind_node(
        database,
        node_id=node,
        execution_node=f"issue:{issue}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )


def narrow_while_occupying(database, *, node, issue, narrowed_claims):
    """Reproduce the INFRA-368 incident shape: rebind ``node`` to a
    NARROWER declared scope while ``issue`` still occupies its lane
    (``OCCUPYING_ISSUE_STATES``) -- ``bind_node_in``'s claim-retention
    union means the binding keeps holding every prior resource too, so
    its ``claims_json`` stays the WIDER, pre-narrowing set even though
    ``work_nodes.claims_json`` (the declared scope) already narrowed.
    """

    current_revision = database.execute(
        "SELECT revision FROM work_node_bindings WHERE node_id=?", (node,)
    ).fetchone()["revision"]
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=node,
        project_key=PROJECT,
        title=issue,
        issue_id=issue,
        claims=narrowed_claims,
    )
    return bind_node(
        database,
        node_id=node,
        execution_node=f"issue:{issue}",
        completion={"kind": "manual"},
        expected_revision=current_revision,
        now=NOW,
    )


def seed_3357_3356_shapes(database):
    seed_binding(
        database,
        node=SOURCE_NODE,
        issue=SOURCE_ISSUE,
        claims=FILES_15,
        state="in_development",
    )
    narrow_while_occupying(
        database, node=SOURCE_NODE, issue=SOURCE_ISSUE, narrowed_claims=FILES_13
    )
    seed_binding(database, node=SIBLING_NODE, issue=SIBLING_ISSUE, claims=FILES_8)


def seed_active_development_claim(database, *, issue_id, cell_id="cell-1"):
    now_iso = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, "
            "cell_id, role, child_lane, state, opened_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'development', '', 'active', ?, ?)",
            (f"wc-{issue_id}", PROJECT, issue_id, cell_id, now_iso, now_iso),
        )


def binding_row(database, node_id):
    return dict(
        database.execute(
            "SELECT * FROM work_node_bindings WHERE node_id=?", (node_id,)
        ).fetchone()
    )


def held_claims(database, node_id):
    return json.loads(
        database.execute(
            "SELECT claims_json FROM work_node_bindings WHERE node_id=?", (node_id,)
        ).fetchone()[0]
    )


def test_transfer_releases_only_the_narrowed_away_files_leaving_sibling_alone(
    database,
):
    """The core INFRA-368 shape: 1ALL-3357's binding still HOLDS the two
    files its declared scope narrowed away; those are exactly what is
    transferable, and 1ALL-3356's binding (8 files, two of which
    genuinely overlap 1ALL-3357's held set) is untouched, byte for
    byte."""

    seed_3357_3356_shapes(database)
    seed_binding(database, node="roadmap:pr2:dest", issue="1ALL-9000", claims=[])
    sibling_before = binding_row(database, SIBLING_NODE)

    receipt = transfer_resources(
        database,
        project_key=PROJECT,
        source_node=SOURCE_NODE,
        destination_node="roadmap:pr2:dest",
        resources=list(NARROWED_AWAY),
        expected_source_revision=2,
        expected_destination_revision=1,
        expected_source_owner=f"issue:{SOURCE_ISSUE}",
        by="merger",
        now=NOW,
    )

    assert receipt.replayed is False
    assert receipt.resources == tuple(sorted(NARROWED_AWAY))
    assert receipt.source_revision == 3
    assert receipt.destination_revision == 2

    source_claims = held_claims(database, SOURCE_NODE)
    assert set(NARROWED_AWAY).isdisjoint(source_claims)
    assert len(source_claims) == 13

    dest_claims = held_claims(database, "roadmap:pr2:dest")
    assert set(dest_claims) == set(NARROWED_AWAY)

    assert binding_row(database, SIBLING_NODE) == sibling_before
    assert len(json.loads(sibling_before["claims_json"])) == 8


def test_infra_364_to_infra_350_shape_moves_exactly_the_named_file(database):
    """The same restriction that blocked moving ``tests/test_db.py`` from
    INFRA-364 to INFRA-350 (narrowing through ``bind_node_in`` alone can
    never release a held resource): this transfer moves exactly that one
    file, merging into -- never overwriting -- the destination's
    existing held claims."""

    seed_binding(
        database,
        node="roadmap:infra-364",
        issue="INFRA-364",
        claims=["file:tests/test_db.py", "file:src/hermes_orchestrator/db.py"],
    )
    seed_binding(
        database,
        node="roadmap:infra-350",
        issue="INFRA-350",
        claims=["file:src/hermes_orchestrator/queue.py"],
    )

    receipt = transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:infra-364",
        destination_node="roadmap:infra-350",
        resources=["file:tests/test_db.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-364",
        by="lead",
        now=NOW,
    )

    assert receipt.resources == ("file:tests/test_db.py",)
    assert held_claims(database, "roadmap:infra-364") == [
        "file:src/hermes_orchestrator/db.py"
    ]
    assert set(held_claims(database, "roadmap:infra-350")) == {
        "file:src/hermes_orchestrator/queue.py",
        "file:tests/test_db.py",
    }


def test_transfer_and_renewal_ignore_another_projects_claim(database):
    resource = "file:shared-name.py"
    seed_binding(database, node="roadmap:local-src", issue="LOCAL-1", claims=[resource])
    seed_binding(
        database, node="roadmap:local-dst", issue="LOCAL-2", claims=[],
        state="in_development"
    )
    seed_binding(
        database, node="roadmap:f", issue="F", claims=[resource],
    )
    database.execute("UPDATE admitted_issues SET project_key='x' WHERE issue_id='F'")
    database.execute("UPDATE work_nodes SET project_key='x' WHERE node_id='roadmap:f'")
    transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:local-src",
        destination_node="roadmap:local-dst",
        resources=[resource],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:LOCAL-1",
        by="lead",
        now=NOW,
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:local-dst", project_key=PROJECT, title="LOCAL-2",
        issue_id="LOCAL-2", claims=[], deliverable="renewed"
    )
    bind_node(
        database, node_id="roadmap:local-dst", execution_node="issue:LOCAL-2",
        completion={"kind": "manual"}, expected_revision=2, now=NOW
    )
    assert held_claims(database, "roadmap:local-dst") == [resource]


def test_replay_is_zero_writes_and_returns_the_same_receipt(database):
    seed_binding(database, node="roadmap:src", issue="INFRA-500", claims=["file:a.py"])
    seed_binding(database, node="roadmap:dst", issue="INFRA-501", claims=[])
    kwargs = dict(
        project_key=PROJECT,
        source_node="roadmap:src",
        destination_node="roadmap:dst",
        resources=["file:a.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-500",
        by="lead",
        now=NOW,
    )

    first = transfer_resources(database, **kwargs)
    assert first.replayed is False

    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    source_before = binding_row(database, "roadmap:src")
    destination_before = binding_row(database, "roadmap:dst")

    second = transfer_resources(database, **kwargs)
    assert second.replayed is True
    assert second == first._replace(replayed=True)

    events_after = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert events_after == events_before
    assert binding_row(database, "roadmap:src") == source_before
    assert binding_row(database, "roadmap:dst") == destination_before


def test_replay_with_a_different_project_key_refuses_unknown_node(database):
    """Merger correction fb662feb (Critical): project_key must be part of
    the transfer identity. Before the fix, a second call naming the same
    node ids/revisions/resources but a DIFFERENT ``project_key`` matched
    the first call's identity hash and returned its receipt instead of
    being refused -- an attacker (or a genuine cross-project mixup)
    could read back a transfer receipt for a project they named no
    binding in at all."""

    seed_binding(
        database, node="roadmap:pk-src", issue="INFRA-1400", claims=["file:pk.py"]
    )
    seed_binding(database, node="roadmap:pk-dst", issue="INFRA-1401", claims=[])

    first = transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:pk-src",
        destination_node="roadmap:pk-dst",
        resources=["file:pk.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-1400",
        by="lead",
        now=NOW,
    )
    assert first.replayed is False

    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    source_before = binding_row(database, "roadmap:pk-src")
    destination_before = binding_row(database, "roadmap:pk-dst")

    # Identical node ids, revisions, owner and resources -- ONLY
    # project_key differs, to a project that owns neither node.
    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key="wrong-project",
            source_node="roadmap:pk-src",
            destination_node="roadmap:pk-dst",
            resources=["file:pk.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-1400",
            by="attacker",
            now=NOW,
        )
    assert excinfo.value.reason == "unknown_node"

    events_after = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert events_after == events_before
    assert binding_row(database, "roadmap:pk-src") == source_before
    assert binding_row(database, "roadmap:pk-dst") == destination_before


def test_replay_with_a_different_owner_refuses_unexpected_owner(database):
    """Same defect, the other omitted field: a second call naming the
    same project/node ids/revisions/resources but a DIFFERENT
    ``expected_source_owner`` must never match the first call's
    identity -- it must fall through to ordinary validation and be
    refused ``unexpected_owner``, never returned the first receipt."""

    seed_binding(
        database, node="roadmap:owner-id-src", issue="INFRA-1410", claims=["file:oi.py"]
    )
    seed_binding(database, node="roadmap:owner-id-dst", issue="INFRA-1411", claims=[])

    first = transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:owner-id-src",
        destination_node="roadmap:owner-id-dst",
        resources=["file:oi.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-1410",
        by="lead",
        now=NOW,
    )
    assert first.replayed is False

    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    source_before = binding_row(database, "roadmap:owner-id-src")
    destination_before = binding_row(database, "roadmap:owner-id-dst")

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:owner-id-src",
            destination_node="roadmap:owner-id-dst",
            resources=["file:oi.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:ATTACKER",
            by="attacker",
            now=NOW,
        )
    assert excinfo.value.reason == "unexpected_owner"

    events_after = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert events_after == events_before
    assert binding_row(database, "roadmap:owner-id-src") == source_before
    assert binding_row(database, "roadmap:owner-id-dst") == destination_before


def test_two_connections_racing_the_same_transfer_have_one_effect(database):
    seed_binding(
        database, node="roadmap:race-src", issue="INFRA-600", claims=["file:race.py"]
    )
    seed_binding(database, node="roadmap:race-dst", issue="INFRA-601", claims=[])
    path = database.execute("PRAGMA database_list").fetchone()[2]
    kwargs = dict(
        project_key=PROJECT,
        source_node="roadmap:race-src",
        destination_node="roadmap:race-dst",
        resources=["file:race.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-600",
        by="racer",
        now=NOW,
    )
    results: list = []
    lock = threading.Lock()

    def run():
        handle = Database.open(Path(path))
        try:
            receipt = transfer_resources(handle, **kwargs)
        finally:
            handle.close()
        with lock:
            results.append(receipt)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 2
    assert sorted(result.replayed for result in results) == [False, True]
    assert results[0].transfer_id == results[1].transfer_id
    assert results[0].source_revision == results[1].source_revision == 2
    assert held_claims(database, "roadmap:race-src") == []
    assert held_claims(database, "roadmap:race-dst") == ["file:race.py"]


# --------------------------------------------------------------------------
# INFRA-371 (Fable correction 00c02a8b) packet 2: bind_node_in renewal must
# prove its declared/retained EXCLUSIVE claims against other bindings,
# other issues' live worktree_leases, and reserved/returned packets -- not
# only other work_node_bindings -- through the SAME canonical worktree
# identity as everything else.
# --------------------------------------------------------------------------


def test_bind_node_in_renewal_succeeds_over_a_file_held_by_another_isolated_binding(
    database,
):
    seed_binding(
        database,
        node="roadmap:renew-file-a",
        issue="INFRA-1200",
        claims=["file:shared.py"],
    )
    seed_binding(database, node="roadmap:renew-file-b", issue="INFRA-1201", claims=[])
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renew-file-b",
        project_key=PROJECT,
        title="INFRA-1201",
        issue_id="INFRA-1201",
        claims=["file:shared.py"],
    )

    bind_node(
        database,
        node_id="roadmap:renew-file-b",
        execution_node="issue:INFRA-1201",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )

    assert held_claims(database, "roadmap:renew-file-a") == ["file:shared.py"]
    assert held_claims(database, "roadmap:renew-file-b") == ["file:shared.py"]


def test_bind_node_in_renewal_refuses_over_another_issues_live_lease(
    database, tmp_path
):
    """INFRA-371 correction db630835, required test 2 (bind renewal):
    another issue's lease is registered through the PRODUCTION
    ``WorktreeLeases.register`` at a symlink ALIAS of a real checkout --
    the typed identity is established there, once -- and the alias is
    then unlinked. A renewal declaring the typed identity of the REAL
    path refuses ``BindingClaimOverlap`` (``claim_overlap_with_other_
    binding``) with zero writes: the binding row keeps its revision and
    no event is journaled. Once that lease is reclaimed the identical
    renewal succeeds -- single canonical ownership, decided by the
    stored identity alone."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "lease-lane", "feature/lease")
    alias = tmp_path / "lease-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-1211",
            repo_path=str(repo),
            path=str(alias),
            branch="feature/lease",
            remote="origin",
        )
    )
    identity = compute_git_worktree_identity(str(lane))
    assert lease.worktree_identity == identity
    alias.unlink()

    seed_binding(database, node="roadmap:renew-lease", issue="INFRA-1210", claims=[])
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renew-lease",
        project_key=PROJECT,
        title="INFRA-1210",
        issue_id="INFRA-1210",
        claims=[identity],
    )
    before = binding_row(database, "roadmap:renew-lease")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renew-lease",
            execution_node="issue:INFRA-1210",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == (identity,)
    assert binding_row(database, "roadmap:renew-lease") == before
    events_after = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert events_after == events_before

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state='reclaimed' WHERE lease_id=?",
            (lease.lease_id,),
        )
    result = bind_node(
        database,
        node_id="roadmap:renew-lease",
        execution_node="issue:INFRA-1210",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert result["revision"] == 2
    assert held_claims(database, "roadmap:renew-lease") == [identity]


def test_bind_node_in_renewal_refuses_over_reserved_or_returned_packet_worktree(
    database, tmp_path
):
    """Required test 2, packet holder: the packet was planned through
    the PRODUCTION ``SubagentPackets.create`` at a symlink alias (its
    identity established there), the alias is gone, and a renewal
    declaring the real checkout's typed identity refuses -- reserved
    and returned alike -- with zero writes, then succeeds once the
    packet is accepted."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "packet-lane", "feature/packet")
    alias = tmp_path / "packet-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    seed_binding(database, node="roadmap:renew-packet", issue="INFRA-1220", claims=[])
    seed_issue(database, "INFRA-1221", state="in_development")
    packet = _production_packet(database, issue_id="INFRA-1221", worktree=str(alias))
    identity = compute_git_worktree_identity(str(lane))
    assert packet.worktree_identity == identity
    _set_packet_state(database, packet.packet_id, "reserved")
    alias.unlink()

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renew-packet",
        project_key=PROJECT,
        title="INFRA-1220",
        issue_id="INFRA-1220",
        claims=[identity],
    )
    before = binding_row(database, "roadmap:renew-packet")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    for state in ("reserved", "returned"):
        _set_packet_state(database, packet.packet_id, state)
        with pytest.raises(BindingClaimOverlap) as excinfo:
            bind_node(
                database,
                node_id="roadmap:renew-packet",
                execution_node="issue:INFRA-1220",
                completion={"kind": "manual"},
                expected_revision=1,
                now=NOW,
            )
        assert excinfo.value.reason == "claim_overlap_with_other_binding"
        assert excinfo.value.resources == (identity,)
        assert binding_row(database, "roadmap:renew-packet") == before
        assert (
            database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == events_before
        )

    _set_packet_state(database, packet.packet_id, "accepted")
    result = bind_node(
        database,
        node_id="roadmap:renew-packet",
        execution_node="issue:INFRA-1220",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert result["revision"] == 2
    assert held_claims(database, "roadmap:renew-packet") == [identity]

    # Exact replay of the established binding: the same row back,
    # no revision bump, no new event.
    events_after_bind = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    replayed = bind_node(
        database,
        node_id="roadmap:renew-packet",
        execution_node="issue:INFRA-1220",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert replayed["revision"] == 2
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        == events_after_bind
    )
    # Stale revision on a DIFFERENT declared scope refuses, zero writes.
    store.upsert_node(
        node_id="roadmap:renew-packet",
        project_key=PROJECT,
        title="INFRA-1220",
        issue_id="INFRA-1220",
        claims=[identity, "file:extra.py"],
    )
    row_before_stale = binding_row(database, "roadmap:renew-packet")
    with pytest.raises(ValueError, match="binding revision changed"):
        bind_node(
            database,
            node_id="roadmap:renew-packet",
            execution_node="issue:INFRA-1220",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert binding_row(database, "roadmap:renew-packet") == row_before_stale


def test_bind_node_in_renewal_over_own_issues_packet_on_a_distinct_worktree_succeeds(
    database, tmp_path
):
    """INFRA-371 follow-up correction (Important, packet 2 decision):
    ``bind_node_in``'s reserved/returned-packet query has NO same-issue
    exclusion -- a packet of the binding's OWN issue is a claim holder
    like any other. This is never reachable as a false positive for a
    GENUINELY isolated same-issue packet, though: distinct physical
    worktrees (distinct typed identities), and overlapping ``file:``
    scope, both stay allowed."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    own_lane = _linked_worktree(repo, tmp_path / "parent-lane", "feature/parent")
    packet_lane = _linked_worktree(repo, tmp_path / "child-lane", "feature/child")

    seed_binding(
        database,
        node="roadmap:renew-own-distinct",
        issue="INFRA-1240",
        claims=[],
        state="in_development",
    )
    packet = _production_packet(
        database, issue_id="INFRA-1240", worktree=str(packet_lane)
    )
    _set_packet_state(database, packet.packet_id, "reserved")
    own_identity = compute_git_worktree_identity(str(own_lane))
    assert own_identity != packet.worktree_identity

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renew-own-distinct",
        project_key=PROJECT,
        title="INFRA-1240",
        issue_id="INFRA-1240",
        # Overlapping ``file:`` scope with the same-issue packet, PLUS a
        # worktree identity distinct from the packet's own -- both allowed.
        claims=["file:src/hermes_orchestrator/foo.py", own_identity],
    )

    bind_node(
        database,
        node_id="roadmap:renew-own-distinct",
        execution_node="issue:INFRA-1240",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )

    assert held_claims(database, "roadmap:renew-own-distinct") == sorted(
        ["file:src/hermes_orchestrator/foo.py", own_identity]
    )


def test_bind_node_in_renewal_over_own_issues_packet_on_same_worktree_refuses(
    database, tmp_path
):
    """The other half of the same decision: a same-issue packet already
    holding the EXACT typed identity this renewal is trying to declare
    -- planned at a symlink alias that no longer exists -- still
    refuses, typed, with zero writes."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "own-shared-lane", "feature/own")
    alias = tmp_path / "own-shared-lane-link"
    alias.symlink_to(lane, target_is_directory=True)

    seed_binding(
        database,
        node="roadmap:renew-own-same-wt",
        issue="INFRA-1241",
        claims=[],
        state="in_development",
    )
    packet = _production_packet(database, issue_id="INFRA-1241", worktree=str(alias))
    _set_packet_state(database, packet.packet_id, "reserved")
    alias.unlink()
    identity = compute_git_worktree_identity(str(lane))
    assert packet.worktree_identity == identity

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renew-own-same-wt",
        project_key=PROJECT,
        title="INFRA-1241",
        issue_id="INFRA-1241",
        claims=[identity],
    )
    before = binding_row(database, "roadmap:renew-own-same-wt")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renew-own-same-wt",
            execution_node="issue:INFRA-1241",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )

    assert excinfo.value.resources == (identity,)
    assert binding_row(database, "roadmap:renew-own-same-wt") == before
    events_after = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert events_after == events_before


# --------------------------------------------------------------------------
# INFRA-371 required test 6: race packet reservation against binding
# renewal, and against resource transfer, for the SAME canonical worktree
# through two REAL sqlite connections. SQLite's own ``BEGIN IMMEDIATE``
# serializes the two writers -- whichever wins commits holding the
# worktree; the loser is refused, typed, with zero effect. Never both.
# --------------------------------------------------------------------------


def test_two_connections_race_packet_reservation_against_binding_renewal(
    database, tmp_path
):
    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "race-bind-lane", "feature/race-bind")
    alias = tmp_path / "race-bind-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    identity = compute_git_worktree_identity(str(lane))

    # An EXISTING (already-bound) roadmap node -- the renewal below is a
    # genuine renewal (bind_node_in's overlap check never runs on a
    # first bind), declaring the canonical worktree as new scope.
    seed_binding(
        database,
        node="roadmap:race-bind",
        issue="INFRA-1300",
        claims=[],
        state="in_development",
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:race-bind",
        project_key=PROJECT,
        title="INFRA-1300",
        issue_id="INFRA-1300",
        claims=[identity],
    )

    seed_issue(database, "INFRA-1301", state="in_development")
    # A symlink alias of the identical real checkout -- its identity
    # established from the alias, which is then unlinked before the race.
    seed_packet(
        database,
        "packet-race-bind",
        issue_id="INFRA-1301",
        state="planned",
        allowed_files=["race.py"],
        worktree=str(alias),
        worktree_identity=compute_git_worktree_identity(str(alias)),
    )
    alias.unlink()

    path = database.path
    results: dict[str, str] = {}
    lock = threading.Lock()

    def run_bind() -> None:
        handle = Database.open(Path(path))
        try:
            try:
                bind_node(
                    handle,
                    node_id="roadmap:race-bind",
                    execution_node="issue:INFRA-1300",
                    completion={"kind": "manual"},
                    expected_revision=1,
                    now=NOW,
                )
                outcome = "bound"
            except BindingClaimOverlap:
                outcome = "refused"
        finally:
            handle.close()
        with lock:
            results["bind"] = outcome

    def run_reserve() -> None:
        handle = Database.open(Path(path))
        try:
            packets = SubagentPackets(
                handle, events=EventStore(handle), now=lambda: NOW
            )
            try:
                packets.reserve(
                    "packet-race-bind",
                    session_id="session-1",
                    tool_use_id="tool-use-race-bind",
                    guard=lambda connection: reservation_guard_in(
                        connection,
                        project_key=PROJECT,
                        issue_id="INFRA-1301",
                        packet_id="packet-race-bind",
                        now=NOW,
                    ),
                )
                outcome = "reserved"
            except PacketRefused:
                outcome = "refused"
        finally:
            handle.close()
        with lock:
            results["reserve"] = outcome

    threads = [
        threading.Thread(target=run_bind),
        threading.Thread(target=run_reserve),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    succeeded = [name for name, outcome in results.items() if outcome != "refused"]
    assert len(succeeded) == 1, results

    packet_state = database.execute(
        "SELECT state FROM subagent_packets WHERE packet_id=?",
        ("packet-race-bind",),
    ).fetchone()[0]
    if results["bind"] == "bound":
        assert held_claims(database, "roadmap:race-bind") == [identity]
        assert packet_state == "planned"
    else:
        assert held_claims(database, "roadmap:race-bind") == []
        assert packet_state == "reserved"

    # Replay: re-running whichever side actually won converges with zero
    # further effect -- the winning bind is recognized as the SAME
    # already-established binding (returned untouched, no revision
    # bump); the losing side's packet stays refusably non-``planned``.
    revision_before_replay = binding_row(database, "roadmap:race-bind")["revision"]
    if results["bind"] == "bound":
        replayed = bind_node(
            database,
            node_id="roadmap:race-bind",
            execution_node="issue:INFRA-1300",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
        assert replayed["revision"] == revision_before_replay
        assert binding_row(database, "roadmap:race-bind")["revision"] == (
            revision_before_replay
        )
    else:
        with pytest.raises(PacketRefused):
            packets = SubagentPackets(
                database, events=EventStore(database), now=lambda: NOW
            )
            packets.reserve(
                "packet-race-bind",
                session_id="session-1",
                tool_use_id="tool-use-race-bind-2",
            )


def test_two_connections_race_foreign_packet_reservation_against_resource_transfer(
    database, tmp_path
):
    """A foreign packet's reservation attempt and a transfer of the SAME
    canonical worktree race across two real connections. The transfer's
    source binding holds the worktree throughout (transfer only ever
    MOVES an existing exclusive claim, never manufactures one), so the
    foreign packet -- a THIRD issue, never the transfer's own source or
    destination -- can never legitimately acquire it either before or
    after the transfer commits: this proves there is no TOCTOU window
    where a concurrent reservation could slip in and end up holding the
    same physical checkout as whichever roadmap node the transfer leaves
    it on, and that the transfer itself converges to exactly one
    committed effect under real concurrent contention.
    """

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "race-transfer-lane", "feature/race-x")
    alias = tmp_path / "race-transfer-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    identity = compute_git_worktree_identity(str(lane))

    seed_binding(
        database,
        node="roadmap:race-xfer-src",
        issue="INFRA-1310",
        claims=[identity],
        state="in_development",
    )
    seed_binding(database, node="roadmap:race-xfer-dst", issue="INFRA-1311", claims=[])

    seed_issue(database, "INFRA-1312", state="in_development")
    seed_packet(
        database,
        "packet-race-xfer",
        issue_id="INFRA-1312",
        state="planned",
        allowed_files=["foreign.py"],
        worktree=str(alias),
        worktree_identity=compute_git_worktree_identity(str(alias)),
    )
    alias.unlink()

    path = database.path
    results: dict[str, str] = {}
    lock = threading.Lock()

    def run_transfer() -> None:
        handle = Database.open(Path(path))
        try:
            try:
                transfer_resources(
                    handle,
                    project_key=PROJECT,
                    source_node="roadmap:race-xfer-src",
                    destination_node="roadmap:race-xfer-dst",
                    resources=[identity],
                    expected_source_revision=1,
                    expected_destination_revision=1,
                    expected_source_owner="issue:INFRA-1310",
                    by="racer",
                    now=NOW,
                )
                outcome = "transferred"
            except ResourceTransferRefused:
                outcome = "refused"
        finally:
            handle.close()
        with lock:
            results["transfer"] = outcome

    def run_reserve() -> None:
        handle = Database.open(Path(path))
        try:
            packets = SubagentPackets(
                handle, events=EventStore(handle), now=lambda: NOW
            )
            try:
                packets.reserve(
                    "packet-race-xfer",
                    session_id="session-1",
                    tool_use_id="tool-use-race-xfer",
                    guard=lambda connection: reservation_guard_in(
                        connection,
                        project_key=PROJECT,
                        issue_id="INFRA-1312",
                        packet_id="packet-race-xfer",
                        now=NOW,
                    ),
                )
                outcome = "reserved"
            except PacketRefused:
                outcome = "refused"
        finally:
            handle.close()
        with lock:
            results["reserve"] = outcome

    threads = [
        threading.Thread(target=run_transfer),
        threading.Thread(target=run_reserve),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    # The transfer always converges to exactly one committed effect; the
    # foreign packet is never able to acquire the same worktree either
    # ordering leaves it on.
    assert results["transfer"] == "transferred"
    assert results["reserve"] == "refused"
    assert held_claims(database, "roadmap:race-xfer-src") == []
    assert held_claims(database, "roadmap:race-xfer-dst") == [identity]
    assert (
        database.execute(
            "SELECT state FROM subagent_packets WHERE packet_id=?",
            ("packet-race-xfer",),
        ).fetchone()[0]
        == "planned"
    )


def test_stale_source_revision_refuses_with_zero_writes(database):
    seed_binding(
        database, node="roadmap:stale-src", issue="INFRA-700", claims=["file:x.py"]
    )
    seed_binding(database, node="roadmap:stale-dst", issue="INFRA-701", claims=[])

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:stale-src",
            destination_node="roadmap:stale-dst",
            resources=["file:x.py"],
            expected_source_revision=99,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-700",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "stale_source_revision"
    assert binding_row(database, "roadmap:stale-src")["revision"] == 1
    assert held_claims(database, "roadmap:stale-src") == ["file:x.py"]


def test_stale_destination_revision_refuses_with_zero_writes(database):
    seed_binding(
        database, node="roadmap:stale-src2", issue="INFRA-702", claims=["file:y.py"]
    )
    seed_binding(database, node="roadmap:stale-dst2", issue="INFRA-703", claims=[])

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:stale-src2",
            destination_node="roadmap:stale-dst2",
            resources=["file:y.py"],
            expected_source_revision=1,
            expected_destination_revision=99,
            expected_source_owner="issue:INFRA-702",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "stale_destination_revision"
    assert binding_row(database, "roadmap:stale-dst2")["revision"] == 1
    assert held_claims(database, "roadmap:stale-src2") == ["file:y.py"]


def test_resumed_source_worker_refuses_source_worker_active(database):
    seed_binding(
        database, node="roadmap:worker-src", issue="INFRA-800", claims=["file:z.py"]
    )
    seed_binding(database, node="roadmap:worker-dst", issue="INFRA-801", claims=[])
    seed_cell(database, cell_id="cell-worker", session_id="session-worker")
    seed_active_development_claim(
        database, issue_id="INFRA-800", cell_id="cell-worker"
    )
    seed_started_execution(
        database,
        session_id="session-worker",
        child_id="child-worker",
        tool_use_id="tool-worker",
    )

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:worker-src",
            destination_node="roadmap:worker-dst",
            resources=["file:z.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-800",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "source_worker_active"
    assert binding_row(database, "roadmap:worker-src")["revision"] == 1
    assert held_claims(database, "roadmap:worker-src") == ["file:z.py"]


def test_unexpected_owner_refuses_with_zero_writes(database):
    seed_binding(
        database, node="roadmap:owner-src", issue="INFRA-900", claims=["file:o.py"]
    )
    seed_binding(database, node="roadmap:owner-dst", issue="INFRA-901", claims=[])

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:owner-src",
            destination_node="roadmap:owner-dst",
            resources=["file:o.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:WRONG-ISSUE",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "unexpected_owner"
    assert binding_row(database, "roadmap:owner-src")["revision"] == 1
    assert held_claims(database, "roadmap:owner-src") == ["file:o.py"]


def test_file_overlap_by_a_third_node_no_longer_refuses_resource_overlap(database):
    """INFRA-371: a ``file:`` resource is edit scope, not an exclusive
    lock -- isolated worktrees make it safe for another binding
    (1ALL-3356's sibling, which also lists this exact file) to already
    declare the same file, so the transfer proceeds instead of refusing
    ``resource_overlap``. The sibling's own holding is untouched."""

    seed_3357_3356_shapes(database)
    seed_binding(database, node="roadmap:pr2:dest2", issue="1ALL-9001", claims=[])
    sibling_before = binding_row(database, SIBLING_NODE)

    receipt = transfer_resources(
        database,
        project_key=PROJECT,
        source_node=SOURCE_NODE,
        destination_node="roadmap:pr2:dest2",
        resources=["file:packages/loan/src/sizer-receipt.ts"],
        expected_source_revision=2,
        expected_destination_revision=1,
        expected_source_owner=f"issue:{SOURCE_ISSUE}",
        by="lead",
        now=NOW,
    )

    assert receipt.replayed is False
    assert receipt.resources == ("file:packages/loan/src/sizer-receipt.ts",)
    assert "file:packages/loan/src/sizer-receipt.ts" not in held_claims(
        database, SOURCE_NODE
    )
    assert held_claims(database, "roadmap:pr2:dest2") == [
        "file:packages/loan/src/sizer-receipt.ts"
    ]
    # The sibling never claimed exclusivity over this file -- its own
    # held set (still naming the same file) is untouched byte for byte.
    assert binding_row(database, SIBLING_NODE) == sibling_before


def test_exclusive_overlap_by_a_third_node_still_refuses_resource_overlap(database):
    """A non-``file:`` (exclusive) resource, such as a typed worktree
    identity, is unaffected by INFRA-371 -- another binding already
    holding it still refuses the transfer with zero writes."""

    identity = text_worktree_identity("/tmp/excl-lane")
    seed_binding(
        database,
        node="roadmap:excl-src",
        issue="INFRA-960",
        claims=[identity],
        state="in_development",
    )
    # INFRA-371 correction 34c0d70b (packet 4): a SECOND live binding
    # holding the identical exclusive identity can no longer be created
    # through the production first bind (it refuses typed), so the
    # historical double-holder shape this transfer must still refuse
    # against is seeded as a pre-correction row directly.
    seed_binding(database, node="roadmap:excl-third", issue="INFRA-961", claims=[])
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_node_bindings SET claims_json=? WHERE node_id=?",
            (json.dumps([identity]), "roadmap:excl-third"),
        )
    seed_binding(database, node="roadmap:excl-dst", issue="INFRA-962", claims=[])

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:excl-src",
            destination_node="roadmap:excl-dst",
            resources=[identity],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-960",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "resource_overlap"
    assert binding_row(database, "roadmap:excl-src")["revision"] == 1
    assert binding_row(database, "roadmap:excl-dst")["revision"] == 1
    assert held_claims(database, "roadmap:excl-src") == [identity]


def test_resource_not_held_by_source_refuses(database):
    seed_binding(
        database,
        node="roadmap:missing-src",
        issue="INFRA-950",
        claims=["file:present.py"],
    )
    seed_binding(database, node="roadmap:missing-dst", issue="INFRA-951", claims=[])

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:missing-src",
            destination_node="roadmap:missing-dst",
            resources=["file:absent.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-950",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "resource_not_held_by_source"


def test_unknown_node_refuses_for_source_and_destination(database):
    seed_binding(
        database, node="roadmap:known", issue="INFRA-960", claims=["file:k.py"]
    )

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:does-not-exist",
            destination_node="roadmap:known",
            resources=["file:k.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-960",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "unknown_node"

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:known",
            destination_node="roadmap:does-not-exist",
            resources=["file:k.py"],
            expected_source_revision=1,
            expected_destination_revision=0,
            expected_source_owner="issue:INFRA-960",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "unknown_node"


def test_third_packets_overlapping_file_scope_no_longer_refuses_transfer(database):
    """INFRA-371 (Fable correction 00c02a8b packet 2): ``file:`` scope is
    edit SCOPE, not an exclusive lock -- a THIRD reserved packet naming
    the SAME file from its own isolated worktree must never refuse a
    transfer of that file between two roadmap bindings any more. This
    replaces the pre-INFRA-371 ``test_conflicting_reservation_refuses``,
    whose refusal was the exact obsolete file-exclusivity behavior this
    correction removes."""

    seed_binding(
        database,
        node="roadmap:cr-src",
        issue="INFRA-970",
        claims=["file:conflict.py"],
    )
    seed_binding(database, node="roadmap:cr-dst", issue="INFRA-971", claims=[])
    seed_issue(database, "INFRA-972", state="in_development")
    seed_packet(
        database,
        "packet-conflict",
        issue_id="INFRA-972",
        state="reserved",
        allowed_files=["conflict.py"],
        worktree="/tmp/cr-packet-own-lane",
    )

    receipt = transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:cr-src",
        destination_node="roadmap:cr-dst",
        resources=["file:conflict.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-970",
        by="lead",
        now=NOW,
    )
    assert receipt.replayed is False
    assert held_claims(database, "roadmap:cr-src") == []
    assert held_claims(database, "roadmap:cr-dst") == ["file:conflict.py"]


@pytest.mark.parametrize("packet_issue", ["INFRA-974", "INFRA-975"])
def test_third_packets_shared_physical_worktree_refuses_transfer_with_zero_writes(
    database, packet_issue
):
    """A destination or third-party reserved packet's EXCLUSIVE physical
    worktree still refuses -- neither binding's revision advances nor is
    a transfer event written. The binding and the transfer both name
    the packet's EXACT stored path in the raw compatibility spelling,
    which resolves at write time through that packet's stored identity."""

    seed_issue(database, "INFRA-975", state="in_development")
    # INFRA-371 correction 34c0d70b (packet 4): the packet is planned
    # (live resolver evidence, not yet a claim holder) when the source
    # first-binds its raw path -- a reserved packet would refuse that
    # first bind typed -- and only then moves to ``reserved``.
    seed_packet(
        database,
        "packet-conflict-2",
        issue_id=packet_issue,
        state="planned",
        allowed_files=["unrelated.py"],
        worktree="/tmp/cr2-shared",
    )
    seed_binding(
        database,
        node="roadmap:cr2-src",
        issue="INFRA-973",
        claims=["worktree:/tmp/cr2-shared"],
    )
    seed_binding(database, node="roadmap:cr2-dst", issue="INFRA-974", claims=[])
    _set_packet_state(database, "packet-conflict-2", "reserved")
    assert held_claims(database, "roadmap:cr2-src") == [
        text_worktree_identity("/tmp/cr2-shared")
    ]

    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    source_before = binding_row(database, "roadmap:cr2-src")
    destination_before = binding_row(database, "roadmap:cr2-dst")

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:cr2-src",
            destination_node="roadmap:cr2-dst",
            resources=["worktree:/tmp/cr2-shared"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-973",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "conflicting_reservation"
    assert binding_row(database, "roadmap:cr2-src") == source_before
    assert binding_row(database, "roadmap:cr2-dst") == destination_before
    events_after = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert events_after == events_before


def test_returned_packets_shared_physical_worktree_also_refuses_transfer(database):
    """A RETURNED packet still holds its worktree claim until
    accepted/rejected/failed settles it -- the SAME claim-holding rule
    ``project_work_graph.build_graph`` already applies elsewhere."""

    # INFRA-371 correction 34c0d70b (packet 4): planned while the source
    # first-binds (a returned packet would refuse that bind typed), then
    # moved to ``returned``.
    seed_packet(
        database,
        "packet-conflict-3",
        issue_id="INFRA-976",
        state="planned",
        allowed_files=["unrelated3.py"],
        worktree="/tmp/cr3-shared",
    )
    seed_binding(
        database,
        node="roadmap:cr3-src",
        issue="INFRA-976",
        claims=["worktree:/tmp/cr3-shared"],
    )
    seed_binding(database, node="roadmap:cr3-dst", issue="INFRA-977", claims=[])
    _set_packet_state(database, "packet-conflict-3", "returned")

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:cr3-src",
            destination_node="roadmap:cr3-dst",
            resources=["worktree:/tmp/cr3-shared"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-976",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "conflicting_reservation"


class _ExplodeOnSecondBindingUpdate:
    """Wraps a real connection and raises AFTER the source binding's
    ``UPDATE`` has actually executed but BEFORE the destination
    binding's ``UPDATE`` runs -- the exact crash window the two-
    projection update spans. Everything else passes straight through to
    the real connection."""

    def __init__(self, connection):
        self._connection = connection
        self._updates = 0

    def execute(self, sql, parameters=()):
        if sql.startswith("UPDATE work_node_bindings"):
            self._updates += 1
            if self._updates == 2:
                raise RuntimeError("simulated crash between projections")
        return self._connection.execute(sql, parameters)


def test_crash_between_projections_leaves_nothing_durable(database):
    seed_binding(
        database, node="roadmap:crash-src", issue="INFRA-980", claims=["file:c.py"]
    )
    seed_binding(database, node="roadmap:crash-dst", issue="INFRA-981", claims=[])

    before_events = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    before_src = binding_row(database, "roadmap:crash-src")
    before_dst = binding_row(database, "roadmap:crash-dst")

    with (
        pytest.raises(RuntimeError, match="simulated crash"),
        database.transaction() as connection,
    ):
        transfer_resources_in(
            _ExplodeOnSecondBindingUpdate(connection),
            project_key=PROJECT,
            source_node="roadmap:crash-src",
            destination_node="roadmap:crash-dst",
            resources=["file:c.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-980",
            by="lead",
            now=NOW,
        )

    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == (
        before_events
    )
    assert binding_row(database, "roadmap:crash-src") == before_src
    assert binding_row(database, "roadmap:crash-dst") == before_dst


def test_unrelated_claims_leases_and_candidates_are_untouched(database):
    seed_binding(
        database, node="roadmap:unrel-src", issue="INFRA-990", claims=["file:u.py"]
    )
    seed_binding(database, node="roadmap:unrel-dst", issue="INFRA-991", claims=[])
    seed_issue(database, "INFRA-992", state="in_development")
    seed_cell(database, cell_id="cell-unrel", session_id="session-unrel")
    seed_active_development_claim(
        database, issue_id="INFRA-992", cell_id="cell-unrel"
    )
    seed_packet(
        database,
        "packet-unrel",
        issue_id="INFRA-992",
        state="reserved",
        allowed_files=["untouched.py"],
    )

    def snapshot():
        return {
            table: [
                dict(row)
                for row in database.execute(
                    f"SELECT * FROM {table} ORDER BY rowid"
                ).fetchall()
            ]
            for table in (
                "work_claims",
                "admitted_issues",
                "subagent_packets",
                "lead_assignments",
            )
        }

    before = snapshot()

    transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:unrel-src",
        destination_node="roadmap:unrel-dst",
        resources=["file:u.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-990",
        by="lead",
        now=NOW,
    )

    assert snapshot() == before


# --------------------------------------------------------------------------
# INFRA-368 pre-submission correction: a transfer must be durable against
# the NEXT bind_node_in renewal (a rebind must never resurrect a resource
# transferred away while another node now holds it), and quiescence must be
# proven from durable rows directly rather than trusted from
# ``active_workers``' best-effort issue attribution.
# --------------------------------------------------------------------------


@pytest.mark.parametrize("resource", ["file:b.py", "shared:database"])
def test_binding_renewal_shares_files_but_not_mutable_resources(database, resource):
    """File authorization can overlap; shared resource ownership cannot."""

    seed_binding(
        database,
        node="roadmap:overlap-src",
        issue="INFRA-1100",
        claims=["file:a.py", resource],
        state="in_development",
    )
    seed_binding(database, node="roadmap:overlap-dst", issue="INFRA-1101", claims=[])

    transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:overlap-src",
        destination_node="roadmap:overlap-dst",
        resources=[resource],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-1100",
        by="lead",
        now=NOW,
    )
    assert held_claims(database, "roadmap:overlap-src") == ["file:a.py"]
    assert held_claims(database, "roadmap:overlap-dst") == [resource]

    # Force a genuine renewal (a scope_hash-affecting field change) while
    # the DECLARED scope still names both files -- never narrowed.
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:overlap-src",
        project_key=PROJECT,
        title="INFRA-1100",
        issue_id="INFRA-1100",
        claims=["file:a.py", resource],
        deliverable="renewed",
    )

    if resource.startswith("file:"):
        bind_node(
            database, node_id="roadmap:overlap-src",
            execution_node="issue:INFRA-1100", completion={"kind": "manual"},
            expected_revision=2, now=NOW,
        )
        assert binding_row(database, "roadmap:overlap-src")["revision"] == 3
        assert held_claims(database, "roadmap:overlap-src") == ["file:a.py", resource]
    else:
        with pytest.raises(BindingClaimOverlap):
            bind_node(
                database, node_id="roadmap:overlap-src",
                execution_node="issue:INFRA-1100", completion={"kind": "manual"},
                expected_revision=2, now=NOW,
            )
        assert binding_row(database, "roadmap:overlap-src")["revision"] == 2
        assert held_claims(database, "roadmap:overlap-src") == ["file:a.py"]
    assert held_claims(database, "roadmap:overlap-dst") == [resource]


def test_true_holders_onward_transfer_survives_sources_stale_wide_renewal(database):
    """INFRA-371 repro: source transfers file:b.py away, then renews with
    its OLD wide declared scope (still naming file:b.py) -- allowed now,
    because file scope may be shared. The destination, the file's TRUE
    current holder, must still be able to transfer that same file onward
    to a third node: the source's stale re-declared scope must never
    spuriously refuse the destination's own legitimate transfer with
    ``resource_overlap``."""

    seed_binding(
        database,
        node="roadmap:true-src",
        issue="INFRA-9001",
        claims=["file:a.py", "file:b.py"],
        state="in_development",
    )
    seed_binding(database, node="roadmap:true-dst", issue="INFRA-9002", claims=[])

    transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:true-src",
        destination_node="roadmap:true-dst",
        resources=["file:b.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-9001",
        by="lead",
        now=NOW,
    )
    assert held_claims(database, "roadmap:true-src") == ["file:a.py"]
    assert held_claims(database, "roadmap:true-dst") == ["file:b.py"]

    # Source renews WITHOUT narrowing declared scope -- still names
    # file:b.py. This is now allowed (file scope may be shared) and
    # resurrects file:b.py into the source's HELD set too.
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:true-src",
        project_key=PROJECT,
        title="INFRA-9001",
        issue_id="INFRA-9001",
        claims=["file:a.py", "file:b.py"],
        deliverable="renewed",
    )
    bind_node(
        database,
        node_id="roadmap:true-src",
        execution_node="issue:INFRA-9001",
        completion={"kind": "manual"},
        expected_revision=2,
        now=NOW,
    )
    assert held_claims(database, "roadmap:true-src") == ["file:a.py", "file:b.py"]
    assert held_claims(database, "roadmap:true-dst") == ["file:b.py"]

    seed_binding(database, node="roadmap:true-third", issue="INFRA-9003", claims=[])

    receipt = transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:true-dst",
        destination_node="roadmap:true-third",
        resources=["file:b.py"],
        expected_source_revision=2,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-9002",
        by="lead",
        now=NOW,
    )

    assert receipt.replayed is False
    assert receipt.resources == ("file:b.py",)
    assert held_claims(database, "roadmap:true-dst") == []
    assert held_claims(database, "roadmap:true-third") == ["file:b.py"]
    # The source's stale re-declared scope is untouched by this transfer
    # -- only the true holder's own binding moved.
    assert held_claims(database, "roadmap:true-src") == ["file:a.py", "file:b.py"]


def test_renewing_source_with_the_narrowed_scope_excludes_the_transferred_file(
    database,
):
    seed_binding(
        database,
        node="roadmap:narrow-src",
        issue="INFRA-1110",
        claims=["file:a.py", "file:b.py"],
        state="in_development",
    )
    seed_binding(database, node="roadmap:narrow-dst", issue="INFRA-1111", claims=[])

    transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:narrow-src",
        destination_node="roadmap:narrow-dst",
        resources=["file:b.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-1110",
        by="lead",
        now=NOW,
    )

    # This time the caller ALSO narrows the declared scope to match --
    # the ordinary, correct follow-up.
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:narrow-src",
        project_key=PROJECT,
        title="INFRA-1110",
        issue_id="INFRA-1110",
        claims=["file:a.py"],
    )
    result = bind_node(
        database,
        node_id="roadmap:narrow-src",
        execution_node="issue:INFRA-1110",
        completion={"kind": "manual"},
        expected_revision=2,
        now=NOW,
    )
    assert json.loads(result["claims_json"]) == ["file:a.py"]
    assert held_claims(database, "roadmap:narrow-src") == ["file:a.py"]
    assert held_claims(database, "roadmap:narrow-dst") == ["file:b.py"]


def test_destination_renewal_keeps_the_resource_it_received(database):
    seed_binding(
        database,
        node="roadmap:keep-src",
        issue="INFRA-1120",
        claims=["file:a.py", "file:b.py"],
        state="in_development",
    )
    seed_binding(
        database,
        node="roadmap:keep-dst",
        issue="INFRA-1121",
        claims=[],
        state="in_development",
    )

    transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:keep-src",
        destination_node="roadmap:keep-dst",
        resources=["file:b.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-1120",
        by="lead",
        now=NOW,
    )
    assert held_claims(database, "roadmap:keep-dst") == ["file:b.py"]

    # Renew the destination with a DIFFERENT declared scope (adding a
    # new file) while it still occupies its lane -- the retention union
    # must keep the resource the transfer just gave it.
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:keep-dst",
        project_key=PROJECT,
        title="INFRA-1121",
        issue_id="INFRA-1121",
        claims=["file:c.py"],
    )
    bind_node(
        database,
        node_id="roadmap:keep-dst",
        execution_node="issue:INFRA-1121",
        completion={"kind": "manual"},
        expected_revision=2,
        now=NOW,
    )
    assert set(held_claims(database, "roadmap:keep-dst")) == {
        "file:b.py",
        "file:c.py",
    }


def test_ordinary_renewal_without_overlap_is_unchanged(database):
    """Regression: a plain narrowing renewal, with no other node ever
    holding anything, still unions exactly as before the correction."""

    seed_binding(
        database,
        node="roadmap:ordinary",
        issue="INFRA-1130",
        claims=["file:a.py", "file:b.py", "file:c.py"],
        state="in_development",
    )
    narrow_while_occupying(
        database,
        node="roadmap:ordinary",
        issue="INFRA-1130",
        narrowed_claims=["file:a.py"],
    )
    assert set(held_claims(database, "roadmap:ordinary")) == {
        "file:a.py",
        "file:b.py",
        "file:c.py",
    }


def test_unattributed_live_execution_refuses_source_worker_unprovable(database):
    seed_binding(
        database,
        node="roadmap:unprovable-src",
        issue="INFRA-1200",
        claims=["file:p.py"],
    )
    seed_binding(database, node="roadmap:unprovable-dst", issue="INFRA-1201", claims=[])
    # A live execution in a cell with NO development claim at all for
    # ANY issue -- unattributable -- while the source issue itself has
    # no claim anywhere either.
    seed_cell(database, cell_id="cell-ambiguous", session_id="session-ambiguous")
    seed_started_execution(
        database,
        session_id="session-ambiguous",
        child_id="child-ambiguous",
        tool_use_id="tool-ambiguous",
    )

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:unprovable-src",
            destination_node="roadmap:unprovable-dst",
            resources=["file:p.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-1200",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "source_worker_unprovable"
    assert binding_row(database, "roadmap:unprovable-src")["revision"] == 1


def test_only_other_issues_workers_still_allows_the_transfer(database):
    seed_binding(
        database, node="roadmap:otherbusy-src", issue="INFRA-1210", claims=["file:q.py"]
    )
    seed_binding(database, node="roadmap:otherbusy-dst", issue="INFRA-1211", claims=[])
    seed_cell(database, cell_id="cell-other-busy", session_id="session-other-busy")
    seed_active_development_claim(
        database, issue_id="INFRA-9999", cell_id="cell-other-busy"
    )
    seed_started_execution(
        database,
        session_id="session-other-busy",
        child_id="child-other-busy",
        tool_use_id="tool-other-busy",
    )

    receipt = transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:otherbusy-src",
        destination_node="roadmap:otherbusy-dst",
        resources=["file:q.py"],
        expected_source_revision=1,
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-1210",
        by="lead",
        now=NOW,
    )
    assert receipt.replayed is False
    assert held_claims(database, "roadmap:otherbusy-dst") == ["file:q.py"]


def test_terminal_source_node_refuses(database):
    seed_binding(
        database, node="roadmap:terminal-src", issue="INFRA-1300", claims=["file:t.py"]
    )
    seed_binding(database, node="roadmap:terminal-dst", issue="INFRA-1301", claims=[])
    database.execute(
        "UPDATE work_nodes SET state='done' WHERE node_id=?",
        ("roadmap:terminal-src",),
    )

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:terminal-src",
            destination_node="roadmap:terminal-dst",
            resources=["file:t.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-1300",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "terminal_node"


def test_terminal_destination_node_refuses(database):
    seed_binding(
        database,
        node="roadmap:terminal-src2",
        issue="INFRA-1310",
        claims=["file:t2.py"],
    )
    seed_binding(database, node="roadmap:terminal-dst2", issue="INFRA-1311", claims=[])
    database.execute(
        "UPDATE work_nodes SET state='cancelled' WHERE node_id=?",
        ("roadmap:terminal-dst2",),
    )

    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:terminal-src2",
            destination_node="roadmap:terminal-dst2",
            resources=["file:t2.py"],
            expected_source_revision=1,
            expected_destination_revision=1,
            expected_source_owner="issue:INFRA-1310",
            by="lead",
            now=NOW,
        )
    assert excinfo.value.reason == "terminal_node"


# --------------------------------------------------------------------------
# INFRA-377 correction (Sol correction ee8375b7): ``work_node_bindings`` has
# no state column and completion never clears ``claims_json``, so a
# historical binding whose owning issue finished long ago must never block
# (nor be resurrectable by) a renewal re-declaring the same claim. The
# corrected rule (packet 1) excludes another binding's claims ONLY when its
# ``execution_node`` is exactly ``issue:<X>``, the joined claim-holding
# node's OWN ``issue_id`` links that SAME ``X`` exactly, and ``X``'s
# ``admitted_issues`` row is itself terminal. The claim-holding node's own
# ``work_nodes.state`` is irrelevant either way -- never required (a stale
# ``planned`` node whose issue is genuinely done still frees its claim) and
# never sufficient alone (a ``done`` node whose issue is still active stays
# blocking). The old, issue-wide ``NODE_TERMINAL`` signal
# (``project_work_graph.issue_execution_active``) is no longer used here at
# all. Packet 2 additionally makes exclusion DURABLE: the reused claim is
# removed from the historical binding's own ``claims_json`` in the same
# transaction, so a later ``transfer_resources`` or ``QueueService.
# reactivate`` can never resurrect it.
# --------------------------------------------------------------------------


def test_terminal_issue_owner_with_non_terminal_node_excluded_from_renewal(
    database, tmp_path
):
    """A historical binding whose owning issue is ``done`` never blocks a
    renewal re-declaring the same claim -- even though the claim-holding
    node's OWN ``work_nodes.state`` stays the default ``planned``
    (non-terminal): the ISSUE's own terminal state plus agreeing linkage is
    what authorizes exclusion, never the node's state. The claim is
    durably released from the historical binding (packet 2), which is left
    holding nothing and bumped to revision 2. INFRA-371 correction
    db630835: the holder's claim was established from a symlink alias
    that no longer exists; the renewal names the real checkout -- one
    typed identity, so the release and the new ownership are exact."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    target = _linked_worktree(repo, tmp_path / "freed-worktree", "feature/freed")
    alias = tmp_path / "freed-worktree-alias"
    alias.symlink_to(target, target_is_directory=True)
    identity = compute_git_worktree_identity(str(alias))
    assert identity == compute_git_worktree_identity(str(target))

    seed_binding(
        database,
        node="roadmap:done-holder",
        issue="INFRA-1410",
        claims=[identity],
        state="done",
    )
    alias.unlink()
    assert (
        database.execute(
            "SELECT state FROM work_nodes WHERE node_id=?", ("roadmap:done-holder",)
        ).fetchone()["state"]
        == "planned"
    )
    seed_binding(database, node="roadmap:renewing-done", issue="INFRA-1411", claims=[])
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renewing-done",
        project_key=PROJECT,
        title="INFRA-1411",
        issue_id="INFRA-1411",
        claims=[compute_git_worktree_identity(str(target))],
    )

    result = bind_node(
        database,
        node_id="roadmap:renewing-done",
        execution_node="issue:INFRA-1411",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )

    assert result["revision"] == 2
    assert json.loads(result["claims_json"]) == [identity]
    assert held_claims(database, "roadmap:renewing-done") == [identity]
    # The historical, terminal-owned binding durably released the claim
    # (packet 2) -- it holds nothing left, and its own revision moved.
    assert held_claims(database, "roadmap:done-holder") == []
    assert binding_row(database, "roadmap:done-holder")["revision"] == 2
    released = [
        json.loads(row["payload_json"])
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type='work_graph.binding.claims_released'"
        ).fetchall()
    ]
    assert released == [
        {
            "node_id": "roadmap:done-holder",
            "execution_node": "issue:INFRA-1410",
            "released_claims": [identity],
            "new_owner_node_id": "roadmap:renewing-done",
        }
    ]


def test_done_claim_holder_node_with_active_issue_still_blocks_renewal(database):
    """A claim-holding node's own terminal ``work_nodes.state`` is NEVER
    sufficient by itself: while its issue is still ACTIVE, the claim stays
    live/blocking -- a node's own stale terminal state must never silently
    free a claim its issue has not actually finished with."""

    seed_binding(
        database,
        node="roadmap:done-node-active-issue",
        issue="INFRA-1480",
        claims=["resource:done-node-claim.py"],
        state="in_development",
    )
    database.execute(
        "UPDATE work_nodes SET state='done' WHERE node_id=?",
        ("roadmap:done-node-active-issue",),
    )

    seed_binding(
        database, node="roadmap:renewing-done-node", issue="INFRA-1481", claims=[]
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renewing-done-node",
        project_key=PROJECT,
        title="INFRA-1481",
        issue_id="INFRA-1481",
        claims=["resource:done-node-claim.py"],
    )
    before_row = binding_row(database, "roadmap:renewing-done-node")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renewing-done-node",
            execution_node="issue:INFRA-1481",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:done-node-claim.py",)
    assert binding_row(database, "roadmap:renewing-done-node") == before_row
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )
    assert held_claims(database, "roadmap:done-node-active-issue") == [
        "resource:done-node-claim.py"
    ]


def test_unrelated_terminal_node_for_same_issue_still_blocks_when_claim_holder_is_live(
    database,
):
    """The old, issue-wide ``NODE_TERMINAL`` classification treated ANY
    unbound terminal ``work_nodes`` row for an issue as proof that a
    DIFFERENT, claim-holding binding for that same issue was excludable --
    even though that claim-holding node was live and the issue itself was
    still active. The corrected rule never uses an issue-wide signal: an
    unrelated terminal roadmap node must never free a claim actually held
    by a different, live node."""

    seed_issue(database, "INFRA-1420", state="queued")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:legacy-1420",
        project_key=PROJECT,
        title="legacy",
        issue_id="INFRA-1420",
        state="done",
    )
    seed_binding(
        database,
        node="roadmap:owner-1420",
        issue="INFRA-1420",
        claims=["resource:legacy-claim.py"],
    )

    seed_binding(
        database, node="roadmap:renewing-legacy", issue="INFRA-1421", claims=[]
    )
    store.upsert_node(
        node_id="roadmap:renewing-legacy",
        project_key=PROJECT,
        title="INFRA-1421",
        issue_id="INFRA-1421",
        claims=["resource:legacy-claim.py"],
    )
    before_row = binding_row(database, "roadmap:renewing-legacy")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renewing-legacy",
            execution_node="issue:INFRA-1421",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:legacy-claim.py",)
    assert binding_row(database, "roadmap:renewing-legacy") == before_row
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )
    # The owner-1420 binding (the one actually excludable-or-not) and the
    # unrelated legacy node are both untouched.
    assert held_claims(database, "roadmap:owner-1420") == ["resource:legacy-claim.py"]
    assert binding_row(database, "roadmap:owner-1420")["revision"] == 1
    assert (
        database.execute(
            "SELECT 1 FROM work_node_bindings WHERE node_id=?",
            ("roadmap:legacy-1420",),
        ).fetchone()
        is None
    )


def test_linkage_mismatch_terminal_issue_still_blocks_renewal(database):
    """``execution_node`` names a TERMINAL issue X, but the joined
    claim-holding node's OWN ``issue_id`` links a DIFFERENT, ACTIVE issue Y
    -- never producible through ``bind_node_in`` itself (it enforces
    ``node.issue_id == the named issue`` at bind time), but defensively
    possible in stored data. Linkage disagreement must stay live/blocking
    -- the stored ``execution_node`` string is never trusted alone."""

    seed_issue(database, "INFRA-1482", state="done")
    seed_issue(database, "INFRA-1483", state="queued")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:mismatched-holder",
        project_key=PROJECT,
        title="INFRA-1483",
        issue_id="INFRA-1483",
        claims=["resource:mismatched-claim.py"],
    )
    mismatched_node = database.execute(
        "SELECT * FROM work_nodes WHERE node_id=?", ("roadmap:mismatched-holder",)
    ).fetchone()
    database.execute(
        "INSERT INTO work_node_bindings(node_id, execution_node, completion_json, "
        "revision, updated_at, scope_hash, claims_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "roadmap:mismatched-holder",
            "issue:INFRA-1482",
            json.dumps({"kind": "manual"}, sort_keys=True, separators=(",", ":")),
            1,
            NOW.isoformat(),
            scope_hash(mismatched_node),
            json.dumps(["resource:mismatched-claim.py"], separators=(",", ":")),
        ),
    )

    seed_binding(
        database, node="roadmap:renewing-mismatched", issue="INFRA-1484", claims=[]
    )
    store.upsert_node(
        node_id="roadmap:renewing-mismatched",
        project_key=PROJECT,
        title="INFRA-1484",
        issue_id="INFRA-1484",
        claims=["resource:mismatched-claim.py"],
    )
    before_row = binding_row(database, "roadmap:renewing-mismatched")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renewing-mismatched",
            execution_node="issue:INFRA-1484",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:mismatched-claim.py",)
    assert binding_row(database, "roadmap:renewing-mismatched") == before_row
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )
    assert held_claims(database, "roadmap:mismatched-holder") == [
        "resource:mismatched-claim.py"
    ]


def test_case_variant_execution_identity_still_blocks_renewal(database):
    seed_binding(
        database,
        node="roadmap:case-holder",
        issue="INFRA-1485",
        claims=["resource:case-claim.py"],
        state="done",
    )
    database.execute(
        "UPDATE work_node_bindings SET execution_node=? WHERE node_id=?",
        ("ISSUE:INFRA-1485", "roadmap:case-holder"),
    )
    seed_binding(database, node="roadmap:case-renewal", issue="INFRA-1486", claims=[])
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:case-renewal",
        project_key=PROJECT,
        title="INFRA-1486",
        issue_id="INFRA-1486",
        claims=["resource:case-claim.py"],
    )
    rows_before = {
        node_id: binding_row(database, node_id)
        for node_id in ("roadmap:case-holder", "roadmap:case-renewal")
    }
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:case-renewal",
            execution_node="issue:INFRA-1486",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )

    assert excinfo.value.resources == ("resource:case-claim.py",)
    assert {
        node_id: binding_row(database, node_id) for node_id in rows_before
    } == rows_before
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        == events_before
    )


def test_in_development_owner_still_blocks_renewal(database):
    seed_binding(
        database,
        node="roadmap:active-holder-dev",
        issue="INFRA-1430",
        claims=["resource:dev-claim.py"],
        state="in_development",
    )
    seed_binding(database, node="roadmap:renewing-dev", issue="INFRA-1431", claims=[])
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renewing-dev",
        project_key=PROJECT,
        title="INFRA-1431",
        issue_id="INFRA-1431",
        claims=["resource:dev-claim.py"],
    )
    before_row = binding_row(database, "roadmap:renewing-dev")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renewing-dev",
            execution_node="issue:INFRA-1431",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:dev-claim.py",)
    assert binding_row(database, "roadmap:renewing-dev") == before_row
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )


def test_review_owner_still_blocks_renewal(database):
    seed_binding(
        database,
        node="roadmap:active-holder-review",
        issue="INFRA-1432",
        claims=["resource:review-claim.py"],
        state="review",
    )
    seed_binding(
        database, node="roadmap:renewing-review", issue="INFRA-1433", claims=[]
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renewing-review",
        project_key=PROJECT,
        title="INFRA-1433",
        issue_id="INFRA-1433",
        claims=["resource:review-claim.py"],
    )
    before_row = binding_row(database, "roadmap:renewing-review")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renewing-review",
            execution_node="issue:INFRA-1433",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:review-claim.py",)
    assert binding_row(database, "roadmap:renewing-review") == before_row
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )


def test_issue_unknown_owner_still_blocks_renewal(database):
    """No ``admitted_issues`` row at all is an ABSENCE of graph data, not
    proof of termination -- it must stay live/blocking."""

    seed_binding(
        database,
        node="roadmap:ghost-holder",
        issue="INFRA-1440",
        claims=["resource:ghost-claim.py"],
    )
    database.execute("DELETE FROM admitted_issues WHERE issue_id=?", ("INFRA-1440",))

    seed_binding(database, node="roadmap:renewing-ghost", issue="INFRA-1441", claims=[])
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renewing-ghost",
        project_key=PROJECT,
        title="INFRA-1441",
        issue_id="INFRA-1441",
        claims=["resource:ghost-claim.py"],
    )
    before_row = binding_row(database, "roadmap:renewing-ghost")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renewing-ghost",
            execution_node="issue:INFRA-1441",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:ghost-claim.py",)
    assert binding_row(database, "roadmap:renewing-ghost") == before_row
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )


def test_non_issue_execution_node_still_blocks_renewal(database):
    """A malformed/non-``issue:`` ``execution_node`` on another binding
    (never producible by ``bind_node_in`` itself, but defensively possible
    in stored data) must stay live/blocking -- never treated as provably
    terminal."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:malformed-holder",
        project_key=PROJECT,
        title="malformed",
        claims=["resource:malformed-claim.py"],
    )
    malformed_node = database.execute(
        "SELECT * FROM work_nodes WHERE node_id=?", ("roadmap:malformed-holder",)
    ).fetchone()
    database.execute(
        "INSERT INTO work_node_bindings(node_id, execution_node, completion_json, "
        "revision, updated_at, scope_hash, claims_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            "roadmap:malformed-holder",
            "not-an-issue-reference",
            json.dumps({"kind": "manual"}, sort_keys=True, separators=(",", ":")),
            1,
            NOW.isoformat(),
            scope_hash(malformed_node),
            json.dumps(["resource:malformed-claim.py"], separators=(",", ":")),
        ),
    )

    seed_binding(
        database, node="roadmap:renewing-malformed", issue="INFRA-1451", claims=[]
    )
    store.upsert_node(
        node_id="roadmap:renewing-malformed",
        project_key=PROJECT,
        title="INFRA-1451",
        issue_id="INFRA-1451",
        claims=["resource:malformed-claim.py"],
    )
    before_row = binding_row(database, "roadmap:renewing-malformed")
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:renewing-malformed",
            execution_node="issue:INFRA-1451",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:malformed-claim.py",)
    assert binding_row(database, "roadmap:renewing-malformed") == before_row
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )


def test_replay_of_renewal_after_terminal_exclusion_is_a_noop(database):
    """The first renewal excludes and durably releases the terminal
    holder's claim (packets 1 and 2); replaying the byte-identical renewal
    afterward hits the existing identical-established-binding early return
    -- zero writes, no new binding revision anywhere, and no second
    ``claims_released`` event."""

    seed_binding(
        database,
        node="roadmap:done-holder-replay",
        issue="INFRA-1460",
        claims=["file:freed-replay.py"],
        state="done",
    )
    seed_binding(
        database, node="roadmap:renewing-replay", issue="INFRA-1461", claims=[]
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renewing-replay",
        project_key=PROJECT,
        title="INFRA-1461",
        issue_id="INFRA-1461",
        claims=["file:freed-replay.py"],
    )

    first = bind_node(
        database,
        node_id="roadmap:renewing-replay",
        execution_node="issue:INFRA-1461",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert first["revision"] == 2
    assert held_claims(database, "roadmap:done-holder-replay") == []
    holder_row_after_first = binding_row(database, "roadmap:done-holder-replay")
    assert holder_row_after_first["revision"] == 2
    events_after_first = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    released_after_first = database.execute(
        "SELECT COUNT(*) FROM events "
        "WHERE event_type='work_graph.binding.claims_released'"
    ).fetchone()[0]
    assert released_after_first == 1

    # Replay the byte-identical renewal -- same executor, completion and
    # scope -- with a STALE expected_revision to prove the identical-
    # binding early return (not a fresh, coincidentally-matching CAS) is
    # what is firing.
    replay = bind_node(
        database,
        node_id="roadmap:renewing-replay",
        execution_node="issue:INFRA-1461",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert replay["revision"] == 2
    assert replay == first
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        == events_after_first
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type='work_graph.binding.claims_released'"
        ).fetchone()[0]
        == released_after_first
    )
    assert held_claims(database, "roadmap:renewing-replay") == ["file:freed-replay.py"]
    assert binding_row(database, "roadmap:done-holder-replay") == holder_row_after_first


def test_terminal_claim_reuse_exposes_exactly_one_runnable_owner_in_build_graph(
    database,
):
    """Follow-on lifecycle transition: once a terminal historical owner's
    claim has been reused (and durably released), the new owner's roadmap
    alias is the graph's one runnable (dispatch-eligible/selected)
    candidate for that resource -- the historical, terminal binding group
    (a DONE issue) never counts as a live conflict that blocks it.

    ``work_nodes.claims_json`` (the DECLARED scope) is a separate,
    permanent record this module never clears -- so the historical node's
    own declared claim can still appear in its ``.claims`` regardless of
    what packet 2 released from ``work_node_bindings``; what actually
    matters for "exactly one runnable owner" is dispatch eligibility,
    which only weighs LIVE (running/occupying) claim holders
    (``project_work_graph``'s own ``running_all_drafts``), never a done
    issue's stale binding group.
    """

    seed_binding(
        database,
        node="roadmap:done-holder-graph",
        issue="INFRA-1485",
        claims=["file:graph-claim.py"],
        state="done",
    )
    seed_binding(
        database, node="roadmap:renewing-graph", issue="INFRA-1486", claims=[]
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:renewing-graph",
        project_key=PROJECT,
        title="INFRA-1486",
        issue_id="INFRA-1486",
        claims=["file:graph-claim.py"],
    )
    bind_node(
        database,
        node_id="roadmap:renewing-graph",
        execution_node="issue:INFRA-1486",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert held_claims(database, "roadmap:done-holder-graph") == []

    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    selection = select_dispatch(graph)
    assert selection.selected == ("roadmap:renewing-graph",)
    assert selected_issue_ids(graph, selection) == {"INFRA-1486"}


def test_terminal_claim_reuse_then_transfer_from_new_owner_succeeds(database):
    """After a terminal-owner reuse durably releases the claim from the
    historical binding, ``transfer_resources`` from the NEW owner must not
    refuse ``resource_overlap`` against the (now claim-free) historical
    binding."""

    seed_binding(
        database,
        node="roadmap:done-holder-transfer",
        issue="INFRA-1490",
        claims=["file:reuse-transfer.py"],
        state="done",
    )
    seed_binding(
        database, node="roadmap:new-owner-transfer", issue="INFRA-1491", claims=[]
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:new-owner-transfer",
        project_key=PROJECT,
        title="INFRA-1491",
        issue_id="INFRA-1491",
        claims=["file:reuse-transfer.py"],
    )
    renewed = bind_node(
        database,
        node_id="roadmap:new-owner-transfer",
        execution_node="issue:INFRA-1491",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert json.loads(renewed["claims_json"]) == ["file:reuse-transfer.py"]
    assert held_claims(database, "roadmap:done-holder-transfer") == []

    seed_binding(
        database, node="roadmap:transfer-destination", issue="INFRA-1492", claims=[]
    )

    receipt = transfer_resources(
        database,
        project_key=PROJECT,
        source_node="roadmap:new-owner-transfer",
        destination_node="roadmap:transfer-destination",
        resources=["file:reuse-transfer.py"],
        expected_source_revision=renewed["revision"],
        expected_destination_revision=1,
        expected_source_owner="issue:INFRA-1491",
        by="lead",
        now=NOW,
    )

    assert receipt.resources == ("file:reuse-transfer.py",)
    assert not receipt.replayed
    assert held_claims(database, "roadmap:new-owner-transfer") == []
    assert held_claims(database, "roadmap:transfer-destination") == [
        "file:reuse-transfer.py"
    ]


def test_terminal_claim_reuse_then_reactivate_old_issue_leaves_one_durable_owner(
    database,
):
    """After a terminal-owner reuse, reactivating the OLD (formerly done)
    issue (``QueueService.reactivate``, INFRA-227) must never revive its
    binding's durable claim: exactly one binding in the project still holds
    it, the new owner, and the old binding's ``claims_json`` no longer
    names it."""

    seed_binding(
        database,
        node="roadmap:done-holder-reactivate",
        issue="INFRA-1493",
        claims=["file:reactivate-claim.py"],
        state="done",
    )
    seed_binding(
        database, node="roadmap:new-owner-reactivate", issue="INFRA-1494", claims=[]
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:new-owner-reactivate",
        project_key=PROJECT,
        title="INFRA-1494",
        issue_id="INFRA-1494",
        claims=["file:reactivate-claim.py"],
    )
    bind_node(
        database,
        node_id="roadmap:new-owner-reactivate",
        execution_node="issue:INFRA-1494",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert held_claims(database, "roadmap:done-holder-reactivate") == []

    queue_service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={PROJECT},
        now=lambda: NOW,
    )
    reactivated = queue_service.reactivate(
        AdmissionRequest(
            issue_id="INFRA-1493",
            project_key=PROJECT,
            linear_priority=1,
            admitted_by="operator",
            instruction_id="reactivate-1493",
        ),
        linear_status="In Development",
    )
    assert reactivated.state is IssueState.QUEUED

    holders = database.execute(
        "SELECT node_id FROM work_node_bindings WHERE claims_json LIKE ?",
        ('%"file:reactivate-claim.py"%',),
    ).fetchall()
    assert [row["node_id"] for row in holders] == ["roadmap:new-owner-reactivate"]
    assert held_claims(database, "roadmap:done-holder-reactivate") == []
    assert held_claims(database, "roadmap:new-owner-reactivate") == [
        "file:reactivate-claim.py"
    ]


def test_reactivated_old_issue_renewing_its_full_scope_refuses_against_the_new_owner(
    database,
):
    """The neighbouring test's exact shape, one step further: after the
    reuse-then-reactivate sequence, the OLD (now-reactivated) issue's
    node still DECLARES its full original scope in ``work_nodes.
    claims_json`` even though its binding's ``claims_json`` was released
    down to empty. A renewal of that OLD node at its full declared scope
    must still be refused -- ``BindingClaimOverlap`` naming the reused
    file -- against the NEW owner that now durably holds it, with zero
    writes: the old binding's row, the new owner's binding row, and the
    events table are all untouched."""

    seed_binding(
        database,
        node="roadmap:done-holder-reactivate-fullscope",
        issue="INFRA-1495",
        claims=["resource:shared.py"],
        state="done",
    )
    seed_binding(
        database,
        node="roadmap:new-owner-reactivate-fullscope",
        issue="INFRA-1496",
        claims=[],
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:new-owner-reactivate-fullscope",
        project_key=PROJECT,
        title="INFRA-1496",
        issue_id="INFRA-1496",
        claims=["resource:shared.py"],
    )
    bind_node(
        database,
        node_id="roadmap:new-owner-reactivate-fullscope",
        execution_node="issue:INFRA-1496",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert held_claims(database, "roadmap:done-holder-reactivate-fullscope") == []
    assert held_claims(database, "roadmap:new-owner-reactivate-fullscope") == [
        "resource:shared.py"
    ]

    queue_service = QueueService(
        database=database,
        events=EventStore(database),
        registered_projects={PROJECT},
        now=lambda: NOW,
    )
    reactivated = queue_service.reactivate(
        AdmissionRequest(
            issue_id="INFRA-1495",
            project_key=PROJECT,
            linear_priority=1,
            admitted_by="operator",
            instruction_id="reactivate-1495",
        ),
        linear_status="In Development",
    )
    assert reactivated.state is IssueState.QUEUED

    # The release (during the reuse renewal above) bumped the OLD
    # binding's revision -- its CURRENT revision must be read fresh
    # rather than assumed to still be the one it was seeded at.
    old_revision = database.execute(
        "SELECT revision FROM work_node_bindings WHERE node_id=?",
        ("roadmap:done-holder-reactivate-fullscope",),
    ).fetchone()["revision"]
    before_old = binding_row(database, "roadmap:done-holder-reactivate-fullscope")
    before_new_owner = binding_row(
        database, "roadmap:new-owner-reactivate-fullscope"
    )
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]

    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id="roadmap:done-holder-reactivate-fullscope",
            execution_node="issue:INFRA-1495",
            completion={"kind": "manual"},
            expected_revision=old_revision,
            now=NOW,
        )
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == ("resource:shared.py",)
    assert (
        binding_row(database, "roadmap:done-holder-reactivate-fullscope")
        == before_old
    )
    assert (
        binding_row(database, "roadmap:new-owner-reactivate-fullscope")
        == before_new_owner
    )
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )


def test_renewal_classification_is_one_bounded_statement_regardless_of_binding_count(
    tmp_path,
):
    """Packet 4: the terminal-classification read is exactly ONE SQL
    statement, joining every OTHER binding in the project in a single
    set-based query -- never a per-binding fan-out. A statement-count
    regression: renewing the same shape of binding with 5, then 60, OTHER
    already-bound nodes in the project must execute the identical
    (bounded) number of SQL statements, and exactly one of them is the
    classification query."""

    def make_database(other_binding_count):
        db = Database.open(tmp_path / f"bounded-{other_binding_count}.db")
        store = WorkGraphStore(db, events=EventStore(db), now=lambda: NOW)
        for index in range(other_binding_count):
            issue_id = f"INFRA-9{index:03d}"
            node_id = f"roadmap:bounded-other-{index}"
            seed_issue(db, issue_id, state="queued")
            store.upsert_node(
                node_id=node_id,
                project_key=PROJECT,
                title=issue_id,
                issue_id=issue_id,
                claims=[f"file:bounded-other-{index}.py"],
            )
            bind_node(
                db,
                node_id=node_id,
                execution_node=f"issue:{issue_id}",
                completion={"kind": "manual"},
                expected_revision=0,
                now=NOW,
            )
        seed_issue(db, "INFRA-9999", state="queued")
        store.upsert_node(
            node_id="roadmap:bounded-target",
            project_key=PROJECT,
            title="INFRA-9999",
            issue_id="INFRA-9999",
            claims=[],
        )
        bind_node(
            db,
            node_id="roadmap:bounded-target",
            execution_node="issue:INFRA-9999",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        return db, store

    def renewal_statements(other_binding_count):
        db, store = make_database(other_binding_count)
        try:
            store.upsert_node(
                node_id="roadmap:bounded-target",
                project_key=PROJECT,
                title="INFRA-9999",
                issue_id="INFRA-9999",
                claims=["file:bounded-renewed.py"],
            )
            statements: list[str] = []
            db._connection.set_trace_callback(statements.append)
            try:
                bind_node(
                    db,
                    node_id="roadmap:bounded-target",
                    execution_node="issue:INFRA-9999",
                    completion={"kind": "manual"},
                    expected_revision=1,
                    now=NOW,
                )
            finally:
                db._connection.set_trace_callback(None)
            return statements
        finally:
            db.close()

    small = renewal_statements(5)
    large = renewal_statements(60)

    def classification_statements(statements):
        marker = "JOIN work_nodes n ON n.node_id = b.node_id"
        return [statement for statement in statements if marker in statement]

    assert len(classification_statements(small)) == 1
    assert len(classification_statements(large)) == 1
    assert len(small) == len(large)


def _declare_contested_scope(database, *, node_id, issue_id):
    """Declare ``resource:contested.py`` in ``node_id``'s DECLARED scope, over
    a FRESH connection onto the same on-disk database -- separate from
    the bind attempt itself, so the bind's own zero-write refusal can be
    checked without the scope-declare write mixed into the same count."""

    path = database.execute("PRAGMA database_list").fetchone()[2]
    handle = Database.open(Path(path))
    try:
        store = WorkGraphStore(handle, events=EventStore(handle), now=lambda: NOW)
        store.upsert_node(
            node_id=node_id,
            project_key=PROJECT,
            title=issue_id,
            issue_id=issue_id,
            claims=["resource:contested.py"],
        )
    finally:
        handle.close()


def _seed_contested_terminal_holder(database):
    seed_binding(
        database,
        node="roadmap:contested-holder",
        issue="INFRA-1470",
        claims=["resource:contested.py"],
        state="done",
    )
    seed_binding(database, node="roadmap:contested-a", issue="INFRA-1471", claims=[])
    seed_binding(database, node="roadmap:contested-b", issue="INFRA-1472", claims=[])


def test_concurrent_renewals_race_for_terminally_freed_claim(database):
    """Packet 3: a REAL two-connection race, not a sequential duplicate.
    Two threads each open their OWN ``Database.open`` connection onto the
    same on-disk database, each read their own binding's current revision,
    and both wait on a ``threading.Barrier(2)`` immediately before calling
    ``bind_node`` -- so both attempts genuinely contend at the ``BEGIN
    IMMEDIATE``/compare-and-set boundary (``busy_timeout`` is already 5000
    ms, so the loser blocks and retries rather than failing outright).
    Exactly one commits and durably holds the claim; the other refuses
    ``BindingClaimOverlap`` against the WINNER's now-live claim (never the
    excluded terminal holder that originally held it), with no binding
    change and no event write for the loser. Ordering is intentionally
    left to the scheduler -- whichever thread's ``BEGIN IMMEDIATE`` wins
    the SQLite write lock first is the winner."""

    _seed_contested_terminal_holder(database)
    path = database.execute("PRAGMA database_list").fetchone()[2]

    _declare_contested_scope(
        database, node_id="roadmap:contested-a", issue_id="INFRA-1471"
    )
    _declare_contested_scope(
        database, node_id="roadmap:contested-b", issue_id="INFRA-1472"
    )

    before_rows = {
        "roadmap:contested-a": binding_row(database, "roadmap:contested-a"),
        "roadmap:contested-b": binding_row(database, "roadmap:contested-b"),
    }
    events_before = {
        node_id: database.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_id=?", (node_id,)
        ).fetchone()[0]
        for node_id in before_rows
    }
    holder_events_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?",
        ("roadmap:contested-holder",),
    ).fetchone()[0]

    barrier = threading.Barrier(2)
    results: dict[str, object] = {}

    def attempt(node_id, issue_id):
        handle = Database.open(Path(path))
        try:
            current_revision = handle.execute(
                "SELECT revision FROM work_node_bindings WHERE node_id=?", (node_id,)
            ).fetchone()["revision"]
            barrier.wait(timeout=5)
            try:
                results[node_id] = bind_node(
                    handle,
                    node_id=node_id,
                    execution_node=f"issue:{issue_id}",
                    completion={"kind": "manual"},
                    expected_revision=current_revision,
                    now=NOW,
                )
            except BindingClaimOverlap as exc:
                results[node_id] = exc
        finally:
            handle.close()

    threads = [
        threading.Thread(target=attempt, args=("roadmap:contested-a", "INFRA-1471")),
        threading.Thread(target=attempt, args=("roadmap:contested-b", "INFRA-1472")),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()

    assert set(results) == {"roadmap:contested-a", "roadmap:contested-b"}
    winners = {
        node_id: value
        for node_id, value in results.items()
        if isinstance(value, dict)
    }
    losers = {
        node_id: value
        for node_id, value in results.items()
        if isinstance(value, BindingClaimOverlap)
    }
    assert len(winners) == 1, results
    assert len(losers) == 1, results
    (winner_node, winner_result) = next(iter(winners.items()))
    (loser_node, loser_exc) = next(iter(losers.items()))

    assert json.loads(winner_result["claims_json"]) == ["resource:contested.py"]
    assert held_claims(database, winner_node) == ["resource:contested.py"]
    assert loser_exc.reason == "claim_overlap_with_other_binding"
    assert loser_exc.resources == ("resource:contested.py",)

    # The loser: no binding change, no event write.
    assert binding_row(database, loser_node) == before_rows[loser_node]
    events_after_loser = database.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?", (loser_node,)
    ).fetchone()[0]
    assert events_after_loser == events_before[loser_node]

    # The winner: exactly one new binding_changed event for itself.
    events_after_winner = database.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?", (winner_node,)
    ).fetchone()[0]
    assert events_after_winner == events_before[winner_node] + 1

    # The terminal holder durably released the claim exactly once, to the
    # winner -- never to the loser, and never twice.
    assert held_claims(database, "roadmap:contested-holder") == []
    holder_events_after = database.execute(
        "SELECT COUNT(*) FROM events WHERE aggregate_id=?",
        ("roadmap:contested-holder",),
    ).fetchone()[0]
    assert holder_events_after == holder_events_before + 1
    released = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE aggregate_id=? "
            "AND event_type='work_graph.binding.claims_released'",
            ("roadmap:contested-holder",),
        ).fetchone()["payload_json"]
    )
    assert released["new_owner_node_id"] == winner_node
    assert released["released_claims"] == ["resource:contested.py"]


# -- INFRA-371 correction db630835: typed worktree identity vocabulary --
# -- (graph_lifecycle half only -- storage/reader wiring is a separate --
# -- slice). Real filesystems throughout: no mock of ``os.path``. -------


def _run_git(args: tuple[str, ...], cwd: Path) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _init_repo(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    _run_git(("init", "-q"), path)
    _run_git(("config", "user.email", "sol@example.com"), path)
    _run_git(("config", "user.name", "Sol"), path)
    (path / "README.md").write_text("seed\n", encoding="utf-8")
    _run_git(("add", "-A"), path)
    _run_git(("commit", "-q", "-m", "seed"), path)


def _init_repo_bare_no_commit(path: Path) -> None:
    """Like :func:`_init_repo` but stages and commits nothing --
    correction 97071647 (Sol packet 1) needs precise control over
    exactly what enters git's index, and when, relative to when the
    identity is (re)computed."""

    path.mkdir(parents=True, exist_ok=True)
    _run_git(("init", "-q"), path)
    _run_git(("config", "user.email", "sol@example.com"), path)
    _run_git(("config", "user.name", "Sol"), path)


def test_compute_worktree_identity_existing_git_checkout_matches_git_identity(
    tmp_path: Path,
) -> None:
    """Existing-dir/git-checkout case: a real git checkout still gets
    exactly :func:`compute_git_worktree_identity`'s typed ``wt:phys:``
    identity."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    assert compute_worktree_identity(str(repo)) == compute_git_worktree_identity(
        str(repo)
    )


def test_compute_worktree_identity_existing_non_git_directory_is_realpath(
    tmp_path: Path,
) -> None:
    """Correction 18656c91: a real, existing non-git directory gets a
    typed ``wt:phys:<uuid>`` identity minted into its own
    ``.hermes-worktree-identity`` marker -- stable across repeat calls
    and a symlink alias of the same real directory, since the marker is
    resolved through realpath first."""

    plain = tmp_path / "plain-dir"
    plain.mkdir()
    alias = tmp_path / "plain-dir-alias"
    alias.symlink_to(plain, target_is_directory=True)

    expected = compute_worktree_identity(str(plain))
    parsed = parse_worktree_identity(expected)
    assert parsed.kind == "phys"
    uuid.UUID(hex=parsed.value)

    marker = plain / ".hermes-worktree-identity"
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8").strip() == parsed.value

    # Idempotent across repeat calls, and a symlink alias of the same
    # real directory converges on the identical value.
    assert compute_worktree_identity(str(plain)) == expected
    assert compute_worktree_identity(str(alias)) == expected


def test_compute_worktree_identity_not_yet_existing_path_refuses_typed(
    tmp_path: Path,
) -> None:
    """Correction 18656c91: the earlier not-yet-existing-path ancestor-
    resolution fallback is GONE entirely -- a path that does not exist
    AT ALL right now (a packet planned before its worktree is
    materialized) is an explicit, typed, zero-write refusal naming
    materialization as the recovery, never a second, comparable
    identity. This replaces the old across-spellings convergence test,
    whose behavior no longer exists."""

    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    future = real_parent / "future-lane" / "child"
    assert not future.exists()

    with pytest.raises(WorktreeIdentityUnprovable, match="materialize"):
        compute_worktree_identity(str(future))

    # A relative spelling of the identical not-yet-existing path refuses
    # exactly the same way -- there is no ancestor to resolve through.
    with pytest.raises(WorktreeIdentityUnprovable, match="materialize"):
        compute_worktree_identity(os.path.relpath(future, tmp_path))


def test_compute_worktree_identity_concurrent_mint_converges_on_one_value(
    tmp_path: Path,
) -> None:
    """Correction 18656c91: two (or more) racing callers minting the
    identity marker for the SAME brand-new, non-git checkout converge on
    one identical ``wt:phys:`` value -- never a split-brain pair of
    markers (:func:`_read_or_mint_identity_marker`'s ``os.link``
    create-if-absent race guard)."""

    fresh = tmp_path / "fresh-dir"
    fresh.mkdir()
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        value = compute_worktree_identity(str(fresh))
        with lock:
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 8
    assert len(set(results)) == 1


@pytest.mark.parametrize(
    "text, expected_kind, expected_value",
    [
        (
            "wt:phys:abcdef0123456789abcdef0123456789",
            "phys",
            "abcdef0123456789abcdef0123456789",
        ),
        (
            "wt:phys:11111111111111111111111111111111",
            "phys",
            "11111111111111111111111111111111",
        ),
        ("wt:issue:INFRA-371", "issue", "INFRA-371"),
        ("wt:issue:A-1", "issue", "A-1"),
        ("wt:legacy:lease-42", "legacy", "lease-42"),
        ("wt:legacy:packet-7", "legacy", "packet-7"),
        ("worktree:INFRA-371", "issue", "INFRA-371"),
        ("worktree:A1-2", "issue", "A1-2"),
        ("worktree:INFRA-0", "issue", "INFRA-0"),
        # Boundary cases: each fails the issue-key shape for a distinct
        # reason, so falls back to the raw path-legacy form -- never
        # misclassified as an issue marker.
        ("worktree:infra-371", "path-legacy", "infra-371"),  # lowercase
        ("worktree:INFRA371", "path-legacy", "INFRA371"),  # no hyphen
        ("worktree:INFRA-", "path-legacy", "INFRA-"),  # no digits after hyphen
        ("worktree:-371", "path-legacy", "-371"),  # no leading letter
        ("worktree:INFRA-371-2", "path-legacy", "INFRA-371-2"),  # trailing text
        ("worktree:/repo/lane", "path-legacy", "/repo/lane"),
        ("worktree:./repo/lane", "path-legacy", "./repo/lane"),
    ],
)
def test_parse_worktree_identity_classification_table(
    text: str, expected_kind: str, expected_value: str
) -> None:
    identity = parse_worktree_identity(text)
    assert identity == WorktreeIdentity(
        kind=expected_kind, value=expected_value, text=text
    )


@pytest.mark.parametrize(
    "text",
    [
        "wt:phys:",
        "wt:issue:not-an-issue-id",
        "wt:legacy:",
        # The old mixed git/path identity scheme is GONE (correction
        # 18656c91): these prefixes are no longer recognized at all --
        # not even as malformed instances of a still-known kind.
        "wt:git:abcdef0123456789/lane",
        "wt:path:/repo/lane",
        "file:src/a.py",
        "not-a-worktree-claim",
        "",
    ],
)
def test_parse_worktree_identity_rejects_malformed_or_foreign_text(text: str) -> None:
    with pytest.raises(ValueError):
        parse_worktree_identity(text)


def test_format_helpers_round_trip_through_parse() -> None:
    phys_text = format_phys_worktree_identity("abc123def456")
    assert phys_text == "wt:phys:abc123def456"
    assert parse_worktree_identity(phys_text) == WorktreeIdentity(
        kind="phys", value="abc123def456", text=phys_text
    )

    issue_text = format_issue_worktree_identity("INFRA-371")
    assert issue_text == "wt:issue:INFRA-371"
    assert parse_worktree_identity(issue_text) == WorktreeIdentity(
        kind="issue", value="INFRA-371", text=issue_text
    )

    legacy_text = format_legacy_worktree_identity("lease-42")
    assert legacy_text == "wt:legacy:lease-42"
    assert parse_worktree_identity(legacy_text) == WorktreeIdentity(
        kind="legacy", value="lease-42", text=legacy_text
    )

    with pytest.raises(ValueError):
        format_issue_worktree_identity("not-an-issue-id")
    with pytest.raises(ValueError):
        format_phys_worktree_identity("")
    with pytest.raises(ValueError):
        format_legacy_worktree_identity("")


def test_compute_git_worktree_identity_primary_checkout_is_main(
    tmp_path: Path,
) -> None:
    """Correction 18656c91: the primary checkout's identity is a typed
    ``wt:phys:<uuid>`` read from -- or minted exactly once into -- its
    own ``.git/hermes-worktree-identity`` marker; calling this again for
    the SAME checkout reads the marker back rather than re-minting."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    identity = compute_git_worktree_identity(str(repo))
    parsed = parse_worktree_identity(identity)
    assert parsed.kind == "phys"
    uuid.UUID(hex=parsed.value)

    marker = repo / ".git" / "hermes-worktree-identity"
    assert marker.is_file()
    assert marker.read_text(encoding="utf-8").strip() == parsed.value

    assert compute_git_worktree_identity(str(repo)) == identity


def test_compute_git_worktree_identity_linked_worktree_named_main_differs_from_primary(
    tmp_path: Path,
) -> None:
    """The historical defect this correction fixes (module docstring):
    the old ``wt:git:<hash-of-common-dir>/<name>`` scheme collided a
    linked worktree administratively named ``main`` with the primary
    checkout itself. Under the new scheme every checkout -- including
    this one -- has its own git dir, so the two never collide even
    though nothing about the name is folded into the identity any
    more."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    primary_identity = compute_git_worktree_identity(str(repo))

    linked_main = _linked_worktree(repo, tmp_path / "main", "feature/linked-main")
    linked_identity = compute_git_worktree_identity(str(linked_main))

    assert linked_identity != primary_identity
    assert compute_git_worktree_identity(str(linked_main)) == linked_identity


def test_compute_git_worktree_identity_stable_after_primary_rename_and_alias_removal(
    tmp_path: Path,
) -> None:
    """An ``os.rename`` of a PRIMARY checkout's own directory carries its
    ``.git`` -- and so its identity marker -- along with it automatically
    (correction 18656c91); a symlink alias resolves to the identical
    identity, and removing the alias (never the real checkout) changes
    nothing."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    original_identity = compute_git_worktree_identity(str(repo))

    parent = tmp_path / "container"
    parent.mkdir()
    renamed = parent / "repo-renamed"
    os.rename(repo, renamed)
    renamed_identity = compute_git_worktree_identity(str(renamed))
    assert renamed_identity == original_identity

    # A symlink alias resolves to the identical identity, and removing
    # the alias (never the real checkout) changes nothing.
    alias = tmp_path / "repo-alias"
    alias.symlink_to(renamed)
    alias_identity = compute_git_worktree_identity(str(alias))
    assert alias_identity == original_identity
    alias.unlink()
    post_unlink_identity = compute_git_worktree_identity(str(renamed))
    assert post_unlink_identity == original_identity


def test_compute_git_worktree_identity_stable_after_linked_worktree_move(
    tmp_path: Path,
) -> None:
    """``git worktree move`` relocates only a linked checkout's WORKING
    directory -- its administrative git dir (and so its identity marker)
    stays put under the common ``.git`` -- so the identity is stable
    across the move (correction 18656c91)."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    linked = _linked_worktree(repo, tmp_path / "movable", "feature/movable")
    original_identity = compute_git_worktree_identity(str(linked))

    moved = tmp_path / "moved-elsewhere"
    _run_git(("worktree", "move", str(linked), str(moved)), repo)

    moved_identity = compute_git_worktree_identity(str(moved))
    assert moved_identity == original_identity


def test_compute_worktree_identity_linked_worktree_admin_dir_removed_refuses_typed(
    tmp_path: Path,
) -> None:
    """Correction 18656c91: deleting a linked worktree's own git
    administrative directory -- never through git's own move machinery
    -- is the NEW unsupported transition: ``compute_worktree_identity``
    refuses typed, naming re-adding/repairing the worktree as the
    recovery, rather than silently minting a fresh, different
    ``.hermes-worktree-identity`` marker for what might still be the
    same physical checkout."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    linked = _linked_worktree(repo, tmp_path / "admin-gone", "feature/admin-gone")
    admin_dir = repo / ".git" / "worktrees" / "admin-gone"
    assert admin_dir.is_dir()
    shutil.rmtree(admin_dir)

    with pytest.raises(WorktreeIdentityUnprovable, match=r"re-add|repair"):
        compute_worktree_identity(str(linked))


def test_compute_worktree_identity_plain_directory_becoming_git_reuses_prior_marker(
    tmp_path: Path,
) -> None:
    """Finding 5 (pre-submission critique, correction 18656c91), refined
    by correction 97071647 (Sol packet 1): a checkout registered as a
    PLAIN (non-git) directory -- minting a ``.hermes-worktree-identity``
    marker at its realpath -- that later becomes a real git checkout
    (``git init`` run inside it) is a SUPPORTED transition: it must
    keep the identical identity, never mint a second, different one
    into the new git admin dir's own marker -- PROVIDED the root marker
    is recomputed while it is still untracked/unstaged, exactly as this
    test does (before the checkout's first ``git add``). That
    recomputation also retires the root marker -- removes it and adds
    it to ``.git/info/exclude`` -- so it survives a LATER ``git add -A``
    over the whole tree, and a fresh clone taken afterwards has no
    marker at all and gets its OWN, distinct identity: the source
    retains its pre-Git identity, and a clone can never inherit it."""

    checkout = tmp_path / "later-becomes-git"
    checkout.mkdir()
    plain_identity = compute_worktree_identity(str(checkout))
    assert parse_worktree_identity(plain_identity).kind == "phys"
    plain_marker = checkout / ".hermes-worktree-identity"
    assert plain_marker.is_file()
    plain_marker_uuid = plain_marker.read_text(encoding="utf-8").strip()

    _init_repo_bare_no_commit(checkout)

    # Recomputed BEFORE anything is ever staged: the root marker is
    # still untracked here, so the migration is safe and fires.
    git_identity = compute_worktree_identity(str(checkout))
    assert git_identity == plain_identity
    git_dir_marker = checkout / ".git" / "hermes-worktree-identity"
    assert git_dir_marker.read_text(encoding="utf-8").strip() == plain_marker_uuid

    # The root marker is retired: removed outright, and excluded so it
    # can never be committed even by a blanket `git add -A` afterwards.
    assert not plain_marker.exists()
    exclude_text = (checkout / ".git" / "info" / "exclude").read_text(
        encoding="utf-8"
    )
    assert "/.hermes-worktree-identity" in exclude_text.splitlines()

    (checkout / "README.md").write_text("seed\n", encoding="utf-8")
    _run_git(("add", "-A"), checkout)
    _run_git(("commit", "-q", "-m", "seed"), checkout)
    assert _run_git(("status", "--porcelain"), checkout) == ""

    # Idempotent: calling again reads the now-installed git-dir marker
    # back, never re-derives from the plain marker a second time.
    assert compute_worktree_identity(str(checkout)) == plain_identity

    # A clone taken now inherits no marker at all -- git never had one
    # to carry -- so it mints its own, distinct physical identity: the
    # source's pre-Git identity was never transferable.
    clone = tmp_path / "later-becomes-git-clone"
    _run_git(("clone", "-q", str(checkout), str(clone)), tmp_path)
    assert not (clone / ".hermes-worktree-identity").exists()
    clone_identity = compute_worktree_identity(str(clone))
    assert parse_worktree_identity(clone_identity).kind == "phys"
    assert clone_identity != plain_identity


def test_compute_git_worktree_identity_refuses_when_root_marker_tracked_by_git(
    tmp_path: Path,
) -> None:
    """Correction 97071647 (Sol packet 1), corrected by correction
    1b5bd510 (Sol packet 1, critical finding 1): the defect
    graph_lifecycle.py:442-448 had before correction 97071647 -- a
    plain-directory root marker swept into git's index (``git add -A``
    over the whole checkout) BEFORE the identity is ever recomputed
    against the new git checkout. Provenance can no longer be proven
    once that has happened (a clone would carry the identical committed
    file, and would silently collide with the source's identity), so
    this refuses typed instead of reusing it -- zero writes, no second
    identity minted either.

    Sol's packet 1 finding: correction 97071647's OWN documented
    recovery (``git rm --cached``) was itself insufficient -- it
    removes the index entry but leaves the copied marker BYTES sitting
    untracked in the working tree, and once the marker has ever been
    committed, those bytes are byte-for-byte indistinguishable from a
    clone's copy of the identical file. So untracking alone must NOT
    recover the checkout's original identity here: the checkout must
    refuse AGAIN (now for historical, not current-index, provenance),
    and only deleting the marker file itself recovers -- with a fresh,
    distinct identity, never the one the committed file named."""

    checkout = tmp_path / "commits-marker-before-recompute"
    checkout.mkdir()
    plain_identity = compute_worktree_identity(str(checkout))
    plain_marker_uuid = parse_worktree_identity(plain_identity).value

    _init_repo_bare_no_commit(checkout)
    # The unsupported ordering: the root marker is swept into the very
    # first commit before this checkout's identity is ever recomputed.
    _run_git(("add", "-A"), checkout)
    _run_git(("commit", "-q", "-m", "seed"), checkout)

    with pytest.raises(WorktreeIdentityUnprovable, match="git rm --cached"):
        compute_worktree_identity(str(checkout))
    with pytest.raises(WorktreeIdentityUnprovable, match="git rm --cached"):
        compute_git_worktree_identity(str(checkout))

    # Never silently mints a fresh git-dir marker while refusing.
    assert not (checkout / ".git" / "hermes-worktree-identity").exists()

    # Step 1 of the documented recovery (untrack) is NECESSARY but not
    # sufficient: the marker was committed, so this refuses AGAIN --
    # now naming the historical-provenance recovery, never silently
    # reusing the untracked copy.
    _run_git(("rm", "--cached", ".hermes-worktree-identity"), checkout)
    with pytest.raises(
        WorktreeIdentityUnprovable, match=r"rm .hermes-worktree-identity"
    ) as excinfo:
        compute_worktree_identity(str(checkout))
    assert "committed at some point" in str(excinfo.value)
    assert not (checkout / ".git" / "hermes-worktree-identity").exists()
    # The stale, untrustworthy working-tree copy is still there -- step
    # 1 alone never deletes it.
    assert (checkout / ".hermes-worktree-identity").exists()

    # Step 2 of the documented recovery: delete the marker file itself.
    # Only now does recomputation succeed -- and it mints a FRESH,
    # DISTINCT identity, never the one the committed file named, since
    # that identity's provenance is no longer exclusive to this
    # checkout. There is no plain marker left to migrate or retire at
    # this point -- the identity is minted directly into the gitdir
    # marker, exactly like an ordinary fresh git checkout that never
    # had a root marker at all.
    (checkout / ".hermes-worktree-identity").unlink()
    recovered_identity = compute_worktree_identity(str(checkout))
    assert recovered_identity != plain_identity
    assert parse_worktree_identity(recovered_identity).value != plain_marker_uuid
    assert parse_worktree_identity(recovered_identity).kind == "phys"
    assert not (checkout / ".hermes-worktree-identity").exists()
    assert (checkout / ".git" / "hermes-worktree-identity").read_text(
        encoding="utf-8"
    ).strip() == parse_worktree_identity(recovered_identity).value


def test_compute_git_worktree_identity_source_and_clone_both_refuse_then_diverge(
    tmp_path: Path,
) -> None:
    """Correction 1b5bd510 (Sol packet 1, critical, required test):
    a plain-directory checkout that commits its root marker before ever
    recomputing its identity, and a REAL ``git clone`` of it, both
    initially refuse typed with the identical tracked-marker reason --
    the clone's index carries the committed file exactly like the
    source's. Applying the documented clone recovery (untrack, then
    delete the copied marker file) mints the clone a fresh, distinct
    identity that never equals the source's original plain identity --
    proving the clone can never inherit the source's identity through
    this path, no matter which side the recovery is applied to."""

    source = tmp_path / "source"
    source.mkdir()
    plain_identity = compute_worktree_identity(str(source))
    source_marker_uuid = parse_worktree_identity(plain_identity).value

    _init_repo_bare_no_commit(source)
    _run_git(("add", "-A"), source)
    _run_git(("commit", "-q", "-m", "seed"), source)

    with pytest.raises(WorktreeIdentityUnprovable, match="git rm --cached"):
        compute_worktree_identity(str(source))

    clone = tmp_path / "clone"
    _run_git(("clone", "-q", str(source), str(clone)), tmp_path)
    # The clone's checkout carries the committed marker file, tracked
    # in its own fresh index exactly like the source's.
    assert (clone / ".hermes-worktree-identity").exists()
    with pytest.raises(WorktreeIdentityUnprovable, match="git rm --cached"):
        compute_worktree_identity(str(clone))

    # Zero writes on either side: no gitdir marker minted while
    # refusing.
    assert not (source / ".git" / "hermes-worktree-identity").exists()
    assert not (clone / ".git" / "hermes-worktree-identity").exists()

    # Apply the documented clone recovery to the CLONE only: untrack,
    # then delete the copied marker file.
    _run_git(("rm", "--cached", ".hermes-worktree-identity"), clone)
    with pytest.raises(
        WorktreeIdentityUnprovable, match=r"rm .hermes-worktree-identity"
    ):
        compute_worktree_identity(str(clone))
    (clone / ".hermes-worktree-identity").unlink()
    clone_identity = compute_worktree_identity(str(clone))

    assert parse_worktree_identity(clone_identity).kind == "phys"
    assert clone_identity != plain_identity
    assert parse_worktree_identity(clone_identity).value != source_marker_uuid


def test_durable_reconciliation_seeds_a_fresh_packet_from_a_live_lease(
    database: Database, tmp_path: Path
) -> None:
    """Sol's packet 1 (correction 4bb79c5b, critical), the EXACT
    reproduction: register a live ``WorktreeLeases`` row while the
    checkout is a plain directory (minting identity I1); turn the
    checkout into a git repository and sweep its root identity marker
    into the very first commit (historical provenance); run the
    documented recovery -- untrack, refuse again, then delete the
    marker file outright -- WITHOUT ever reclaiming the lease; then
    plan a ``SubagentPackets`` packet for a DIFFERENT issue at the
    identical path.

    Before this correction, ``create`` would silently mint a THIRD,
    different identity here, leaving the lease and the new packet as
    two live rows that both believe they exclusively own the identical
    checkout. Now ``create`` -- the production write boundary --
    consults the still-live lease's own durable identity before
    minting, reconciles the fresh git-dir marker onto it, and journals
    ``subagent_packet.identity_reseeded`` naming the lease row it came
    from, so the packet and the lease agree -- and the ordinary
    same-checkout conflict machinery (``build_graph``) now correctly
    parks the new packet as a worktree conflict against the lease's own
    issue, rather than admitting two independent live owners."""

    shared = tmp_path / "shared-checkout"
    shared.mkdir()

    seed_issue(database, "INFRA-9700", state="in_development")
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: "lease-shared-1",
        worktree_identity=compute_worktree_identity,
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-9700",
            repo_path=str(tmp_path),
            path=str(shared),
            branch="feature/infra-9700",
            remote="origin",
        )
    )
    original_identity = lease.worktree_identity
    assert parse_worktree_identity(original_identity).kind == "phys"

    # Turn the checkout into a git repository, sweeping the root
    # identity marker into its very first commit before ever
    # recomputing the identity -- the unsupported ordering.
    _run_git(("init", "-q"), shared)
    _run_git(("config", "user.email", "sol@example.com"), shared)
    _run_git(("config", "user.name", "Sol"), shared)
    _run_git(("add", "-A"), shared)
    _run_git(("commit", "-q", "-m", "seed"), shared)

    with pytest.raises(WorktreeIdentityUnprovable, match="git rm --cached"):
        compute_worktree_identity(str(shared))

    # Documented recovery step 1: untrack. Alone, not enough -- the
    # marker was committed, so this refuses again for historical
    # provenance.
    _run_git(("rm", "--cached", ".hermes-worktree-identity"), shared)
    with pytest.raises(
        WorktreeIdentityUnprovable, match=r"rm .hermes-worktree-identity"
    ):
        compute_worktree_identity(str(shared))

    # Documented recovery step 2: delete the marker file outright.
    # BOTH marker locations (root file, git-dir marker) are now empty
    # -- but the lease is STILL LIVE, still naming ITS ORIGINAL
    # identity, at the identical path: exactly the durable evidence
    # Sol's packet 1 requires the next write to consult before minting.
    (shared / ".hermes-worktree-identity").unlink()
    assert database.execute(
        "SELECT state, worktree_identity FROM worktree_leases WHERE lease_id = ?",
        (lease.lease_id,),
    ).fetchone()[:] == ("active", original_identity)

    seed_issue(database, "INFRA-9701", state="in_development")
    packet = _production_packet(database, issue_id="INFRA-9701", worktree=str(shared))

    assert packet.worktree_identity == original_identity
    assert (
        database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE lease_id = ?",
            (lease.lease_id,),
        ).fetchone()[0]
        == original_identity
    )

    reseed_payloads = [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'subagent_packet.identity_reseeded'"
        ).fetchall()
    ]
    assert len(reseed_payloads) == 1
    assert reseed_payloads[0]["worktree_identity"] == original_identity
    assert reseed_payloads[0]["source_rows"] == [f"worktree_leases:{lease.lease_id}"]
    # No spurious reconciliation event on the LEASE side -- only the
    # NEW packet write actually reconciled anything this scenario.
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'worktree.identity_reseeded'"
        ).fetchone()[0]
        == 0
    )

    # The ordinary same-checkout conflict machinery now sees ONE
    # exclusive checkout, not two independent ones.
    from hermes_orchestrator.project_work_graph import (
        issue_node_id as _issue_node_id_for_graph,
    )
    from hermes_orchestrator.project_work_graph import (
        packet_node_id as _packet_node_id_for_graph,
    )

    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    node = next(
        n
        for n in graph.nodes
        if n.node_id == _packet_node_id_for_graph(packet.packet_id)
    )
    assert node.dispatch_eligible is False
    assert node.parked_reason == (
        f"worktree conflict with running node {_issue_node_id_for_graph('INFRA-9700')}"
    )

    # Reopening/retrying never creates a second durable identity: a
    # bare recompute right now just re-reads the SAME reconciled
    # git-dir marker.
    assert compute_git_worktree_identity(str(shared)) == original_identity


def test_durable_reconciliation_seeds_a_fresh_lease_from_a_live_packet(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), required test (e),
    the symmetric mirror of
    :func:`test_durable_reconciliation_seeds_a_fresh_packet_from_a_live_
    lease` above through the OTHER live write boundary
    (``WorktreeLeases.register``): a live ``SubagentPackets`` row keeps
    naming identity I1 through the identical plain-to-git historical-
    marker-recovery scenario, and a FRESH ``WorktreeLeases.register`` at
    the same checkout afterwards must reconcile onto it -- this is the
    ONE clean, no-crash ``on_identity_reseeded``-fires-this-call case
    for the lease-side boundary, journaling exactly one
    ``worktree.identity_reseeded`` event naming the packet row it came
    from, and zero ``subagent_packet.identity_reseeded`` events (the
    packet write itself never reconciled anything -- it planned the
    checkout's ORIGINAL identity)."""

    shared = tmp_path / "lease-from-packet-shared"
    shared.mkdir()

    seed_issue(database, "INFRA-9790", state="in_development")
    plain_packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
    )
    packet = plain_packets.create(
        issue_id="INFRA-9790",
        project_key=PROJECT,
        cell_id="cell-1",
        session_id="session-1",
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree=str(shared),
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    original_identity = packet.worktree_identity
    assert parse_worktree_identity(original_identity).kind == "phys"

    # Turn the checkout into a git repository, sweeping the root
    # identity marker into its very first commit before ever
    # recomputing the identity -- the unsupported ordering.
    _run_git(("init", "-q"), shared)
    _run_git(("config", "user.email", "sol@example.com"), shared)
    _run_git(("config", "user.name", "Sol"), shared)
    _run_git(("add", "-A"), shared)
    _run_git(("commit", "-q", "-m", "seed"), shared)

    with pytest.raises(WorktreeIdentityUnprovable, match="git rm --cached"):
        compute_worktree_identity(str(shared))
    _run_git(("rm", "--cached", ".hermes-worktree-identity"), shared)
    with pytest.raises(
        WorktreeIdentityUnprovable, match=r"rm .hermes-worktree-identity"
    ):
        compute_worktree_identity(str(shared))
    (shared / ".hermes-worktree-identity").unlink()
    assert (
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()[0]
        == original_identity
    )

    seed_issue(database, "INFRA-9791", state="in_development")
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: "lease-from-packet-1",
        worktree_identity=compute_git_worktree_identity,
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-9791",
            repo_path=str(tmp_path),
            path=str(shared),
            branch="feature/infra-9791",
            remote="origin",
        )
    )

    assert lease.worktree_identity == original_identity
    assert (
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            (packet.packet_id,),
        ).fetchone()[0]
        == original_identity
    )

    reseed_payloads = [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'worktree.identity_reseeded'"
        ).fetchall()
    ]
    assert len(reseed_payloads) == 1
    assert reseed_payloads[0]["worktree_identity"] == original_identity
    assert reseed_payloads[0]["source_rows"] == [
        f"subagent_packets:{packet.packet_id}"
    ]
    # No spurious reconciliation event on the PACKET side -- only the
    # NEW lease write actually reconciled anything this scenario.
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'subagent_packet.identity_reseeded'"
        ).fetchone()[0]
        == 0
    )
    assert compute_git_worktree_identity(str(shared)) == original_identity


def test_reseed_journal_recovers_after_marker_mint_transaction_rollback(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), case 2 -- the
    ``SubagentPackets.create`` write boundary: the git-dir marker mint
    (a real filesystem write, never part of the SQL transaction) can
    outlive a rolled-back row/event commit. Force that exact crash --
    the marker is installed from the ONE durable seed, then the
    transaction rolls back before either event is appended -- then
    retry through a genuine close/reopen of the database (never just a
    second call on the same live objects). The retry must find the
    already-installed marker, still recognize it as reconciled from the
    durable seed (``resolve_and_compute_worktree_identity_in`` now
    compares the FINAL identity to the seed, not whether THIS call
    minted it), and commit exactly one matching row and exactly one
    ``subagent_packet.identity_reseeded`` event naming the durable
    source, on the transaction that finally commits."""

    shared = tmp_path / "reseed-rollback"
    _init_repo(shared)
    seed_a = format_phys_worktree_identity("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    seed_issue(database, "INFRA-9702", state="in_development")
    seed_lease(
        database,
        issue_id="INFRA-9702",
        path=shared,
        worktree_identity=seed_a,
    )
    seed_issue(database, "INFRA-9703", state="in_development")

    crashing_events = EventStore(database)
    crashing_events.append = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("simulated crash after marker mint")
    )
    packets = SubagentPackets(
        database,
        events=crashing_events,
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        packets.create(
            issue_id="INFRA-9703",
            project_key=PROJECT,
            cell_id="cell-1",
            session_id="session-1",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree=str(shared),
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )

    # The marker mint survived the rollback -- proving the retry below
    # genuinely exercises the crash-recovery path, not a fresh mint.
    git_dir = Path(
        subprocess.run(
            ("git", "rev-parse", "--git-dir"),
            cwd=shared,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    if not git_dir.is_absolute():
        git_dir = shared / git_dir
    assert (git_dir / "hermes-worktree-identity").exists()
    assert (
        database.execute(
            "SELECT COUNT(*) FROM subagent_packets WHERE issue_id = 'INFRA-9703'"
        ).fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded'"
        ).fetchone()[0]
        == 0
    )

    # A genuine close/reopen restart, never just a retry on the same
    # live Python objects, before the retry that finally commits.
    db_path = Path(str(database.execute("PRAGMA database_list").fetchone()[2]))
    reopened = Database.open(db_path)
    try:
        packet = _production_packet(
            reopened, issue_id="INFRA-9703", worktree=str(shared)
        )
        assert packet.worktree_identity == seed_a

        rows = reopened.execute(
            "SELECT packet_id, worktree_identity FROM subagent_packets "
            "WHERE issue_id = 'INFRA-9703'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["worktree_identity"] == seed_a

        reseed_events = reopened.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded'"
        ).fetchall()
        assert len(reseed_events) == 1
        payload = json.loads(reseed_events[0]["payload_json"])
        assert payload["source_rows"] == ["worktree_leases:lease-INFRA-9702"]

        # Correction 45505909 (Sol packet 1, critical): the retry that
        # finally committed the event is the operation that APPENDED
        # it -- ``_append_identity_reseeded`` leaves the sidecar in
        # place for a later operation to find, never removes it itself.
        sidecar = Path(
            graph_lifecycle.reseed_evidence_path(
                str(git_dir / "hermes-worktree-identity")
            )
        )
        assert sidecar.exists()
        assert sidecar.read_text(encoding="utf-8").strip() == (
            parse_worktree_identity(seed_a).value
        )

        # A further, wholly ordinary packet create at the identical
        # checkout must NOT journal a second, duplicate event for the
        # identical identity -- durable dedupe finds the event this
        # retry just committed and appends nothing -- and it is the one
        # that finally removes the now-redundant sidecar.
        seed_issue(reopened, "INFRA-9704", state="in_development")
        further = _production_packet(
            reopened, issue_id="INFRA-9704", worktree=str(shared)
        )
        assert further.worktree_identity == seed_a
        reseed_events_after = reopened.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded'"
        ).fetchall()
        assert len(reseed_events_after) == 1
        assert not sidecar.exists()
    finally:
        reopened.close()


def test_lease_reseed_journal_recovers_after_marker_mint_transaction_rollback(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), case 2 -- the
    ``WorktreeLeases.register_in`` write boundary, symmetric to the
    ``SubagentPackets.create`` case above: the same durable-seeded
    marker mint can outlive a rolled-back ``worktree.registered``
    transaction. The retry, through a genuine close/reopen, must commit
    exactly one matching lease row and exactly one
    ``worktree.identity_reseeded`` event naming the durable source."""

    shared = tmp_path / "lease-reseed-rollback"
    _init_repo(shared)
    seed_a = format_phys_worktree_identity("cccccccccccccccccccccccccccccccc")
    seed_issue(database, "INFRA-9740", state="in_development")
    # INFRA-371 correction 34c0d70b (packet 2): a ``planned`` packet is
    # durable seed evidence (``NON_TERMINAL_PACKET_STATES``) without
    # HOLDING the checkout -- a reserved/returned packet of another
    # issue now refuses this lease registration typed instead.
    seed_packet(
        database,
        "pkt-lease-reseed-source",
        issue_id="INFRA-9740",
        state="planned",
        worktree=str(shared),
        worktree_identity=seed_a,
    )
    seed_issue(database, "INFRA-9741", state="in_development")

    crashing_events = EventStore(database)
    crashing_events.append = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("simulated crash after marker mint")
    )
    leases = WorktreeLeases(
        database,
        crashing_events,
        now=lambda: NOW,
        ids=lambda: "lease-INFRA-9741",
        worktree_identity=compute_git_worktree_identity,
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        leases.register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id="INFRA-9741",
                repo_path=str(tmp_path),
                path=str(shared),
                branch="feature/infra-9741",
                remote="origin",
            )
        )

    git_dir = Path(
        subprocess.run(
            ("git", "rev-parse", "--git-dir"),
            cwd=shared,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    if not git_dir.is_absolute():
        git_dir = shared / git_dir
    assert (git_dir / "hermes-worktree-identity").exists()
    assert (
        database.execute(
            "SELECT COUNT(*) FROM worktree_leases WHERE issue_id = 'INFRA-9741'"
        ).fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'worktree.identity_reseeded'"
        ).fetchone()[0]
        == 0
    )

    db_path = Path(str(database.execute("PRAGMA database_list").fetchone()[2]))
    reopened = Database.open(db_path)
    try:
        reopened_leases = WorktreeLeases(
            reopened,
            EventStore(reopened),
            now=lambda: NOW,
            ids=lambda: "lease-INFRA-9741",
            worktree_identity=compute_git_worktree_identity,
        )
        lease = reopened_leases.register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id="INFRA-9741",
                repo_path=str(tmp_path),
                path=str(shared),
                branch="feature/infra-9741",
                remote="origin",
            )
        )
        assert lease.worktree_identity == seed_a

        rows = reopened.execute(
            "SELECT lease_id, worktree_identity FROM worktree_leases "
            "WHERE issue_id = 'INFRA-9741'"
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["worktree_identity"] == seed_a

        reseed_events = reopened.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'worktree.identity_reseeded'"
        ).fetchall()
        assert len(reseed_events) == 1
        payload = json.loads(reseed_events[0]["payload_json"])
        assert payload["source_rows"] == ["subagent_packets:pkt-lease-reseed-source"]

        # Correction 45505909 (Sol packet 1, critical): the retry that
        # finally committed the event APPENDED it, so the sidecar is
        # left in place for a later operation to find.
        sidecar = Path(
            graph_lifecycle.reseed_evidence_path(
                str(git_dir / "hermes-worktree-identity")
            )
        )
        assert sidecar.exists()
        assert sidecar.read_text(encoding="utf-8").strip() == (
            parse_worktree_identity(seed_a).value
        )

        # A further, wholly ordinary write against the identical
        # checkout -- a packet create, this time, proving the dedupe is
        # keyed on the IDENTITY, not the event type -- must NOT journal
        # a second, duplicate event, and is the one that finally removes
        # the now-redundant sidecar.
        seed_issue(reopened, "INFRA-9742", state="in_development")
        further = _production_packet(
            reopened, issue_id="INFRA-9742", worktree=str(shared)
        )
        assert further.worktree_identity == seed_a
        reseed_events_after = reopened.execute(
            "SELECT payload_json FROM events WHERE event_type IN "
            "('worktree.identity_reseeded', 'subagent_packet.identity_reseeded')"
        ).fetchall()
        assert len(reseed_events_after) == 1
        assert not sidecar.exists()
    finally:
        reopened.close()


def test_ordinary_creates_and_registers_against_an_established_checkout_never_reseed(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), the CONFIRMED
    finding this correction fixes: before this correction,
    ``resolve_and_compute_worktree_identity_in`` returned
    ``reconciled_from = seed.sources`` whenever the final identity
    merely EQUALED the durable seed -- true for EVERY ordinary
    packet/lease write against a checkout that already has a matching
    marker and one live row, not only a genuine reconciliation. That
    turned a rare, one-time diagnostic into unbounded per-write noise:
    reproduced here EXACTLY as Sol's finding describes it -- seed a
    lease at ``P`` (an ordinary fresh mint, no durable evidence existed
    yet to reconcile from), then create THREE packets at ``P`` through
    the production ``SubagentPackets.create`` boundary and register a
    SECOND lease through ``WorktreeLeases.register_in`` (after
    reclaiming the first, since only one lease may be live per path) --
    every one of these is an ORDINARY read of the identical,
    already-established marker, with no pending reseed-evidence sidecar
    ever written for it, so NONE of them may journal a
    ``*.identity_reseeded`` event. Every row nonetheless converges on
    the identical identity."""

    shared = tmp_path / "ordinary-shared"
    _init_repo(shared)

    seed_issue(database, "INFRA-9760", state="in_development")
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: "lease-ordinary-1",
        worktree_identity=compute_git_worktree_identity,
    )
    first_lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-9760",
            repo_path=str(tmp_path),
            path=str(shared),
            branch="feature/infra-9760",
            remote="origin",
        )
    )
    canonical_identity = first_lease.worktree_identity
    assert parse_worktree_identity(canonical_identity).kind == "phys"
    # The very first registration at a genuinely new checkout has no
    # durable evidence to reconcile from either -- it is a fresh mint,
    # not a reseed.
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'worktree.identity_reseeded'"
        ).fetchone()[0]
        == 0
    )
    # No sidecar either: this was a genuinely fresh, unseeded mint.
    marker_path = shared / ".git" / "hermes-worktree-identity"
    sidecar = Path(graph_lifecycle.reseed_evidence_path(str(marker_path)))
    assert not sidecar.exists()

    packet_identities = []
    for n in range(3):
        issue_id = f"INFRA-976{n + 1}"
        seed_issue(database, issue_id, state="in_development")
        packet = _production_packet(database, issue_id=issue_id, worktree=str(shared))
        packet_identities.append(packet.worktree_identity)
        assert not sidecar.exists()

    # Reclaim the first lease (direct SQL -- the full ``reclaim`` flow
    # needs remote-verified checkpoint proof, irrelevant to this test)
    # so a SECOND lease may be registered live at the identical path.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
            (first_lease.lease_id,),
        )
    seed_issue(database, "INFRA-9765", state="in_development")
    second_leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: "lease-ordinary-2",
        worktree_identity=compute_git_worktree_identity,
    )
    second_lease = second_leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-9765",
            repo_path=str(tmp_path),
            path=str(shared),
            branch="feature/infra-9765",
            remote="origin",
        )
    )

    assert all(identity == canonical_identity for identity in packet_identities)
    assert second_lease.worktree_identity == canonical_identity
    assert not sidecar.exists()
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('worktree.identity_reseeded', 'subagent_packet.identity_reseeded')"
        ).fetchone()[0]
        == 0
    )


def test_competing_creates_after_rolled_back_reseed_converge_once(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), required test (c):
    two concurrent ``SubagentPackets.create`` calls, each on its own
    real ``sqlite3``-backed connection to the SAME database file, both
    against a checkout whose git-dir marker was already installed by an
    EARLIER attempt that crashed before its own row/event ever committed
    (exactly :func:`test_reseed_journal_recovers_after_marker_mint_
    transaction_rollback`'s own setup) -- so BOTH calls read the
    identical, already-established marker and its still-pending
    reseed-evidence sidecar. SQLite's own writer lock serializes their
    two ``BEGIN IMMEDIATE`` transactions -- whichever commits FIRST
    durably records the ONE ``subagent_packet.identity_reseeded`` event
    and leaves the sidecar in place; the second's own durable dedupe
    check then finds that event already committed, appends nothing, and
    is the one that finally removes the now-redundant sidecar. Two
    independent packet rows are created either way (packet creation
    itself is never CAS-gated the way the reseed event is), both
    sharing the identical reconciled identity, with exactly one event
    between them."""

    shared = tmp_path / "competing-create-shared"
    _init_repo(shared)
    seed_a = format_phys_worktree_identity("dddddddddddddddddddddddddddddddd")
    seed_issue(database, "INFRA-9770", state="in_development")
    seed_lease(
        database,
        issue_id="INFRA-9770",
        path=shared,
        worktree_identity=seed_a,
    )

    # An earlier attempt crashes AFTER the seeded marker mint (and its
    # sidecar) but BEFORE its own row/event ever commits.
    crashing_events = EventStore(database)
    crashing_events.append = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("simulated crash after marker mint")
    )
    seed_issue(database, "INFRA-9771", state="in_development")
    crashing_packets = SubagentPackets(
        database,
        events=crashing_events,
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        crashing_packets.create(
            issue_id="INFRA-9771",
            project_key=PROJECT,
            cell_id="cell-1",
            session_id="session-1",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree=str(shared),
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
    git_dir = Path(
        subprocess.run(
            ("git", "rev-parse", "--git-dir"),
            cwd=shared,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    )
    if not git_dir.is_absolute():
        git_dir = shared / git_dir
    marker_path = git_dir / "hermes-worktree-identity"
    assert marker_path.exists()
    sidecar = Path(graph_lifecycle.reseed_evidence_path(str(marker_path)))
    assert sidecar.exists()
    assert sidecar.read_text(encoding="utf-8").strip() == (
        parse_worktree_identity(seed_a).value
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM subagent_packets WHERE issue_id = 'INFRA-9771'"
        ).fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded'"
        ).fetchone()[0]
        == 0
    )

    seed_issue(database, "INFRA-9772", state="in_development")
    seed_issue(database, "INFRA-9773", state="in_development")
    db_path = Path(str(database.execute("PRAGMA database_list").fetchone()[2]))

    barrier = threading.Barrier(2, timeout=5)
    results: dict[str, object] = {}
    errors: list[BaseException] = []

    def run(label: str, issue_id: str) -> None:
        connection = Database.open(db_path, busy_timeout_ms=5000)
        try:
            packets = SubagentPackets(
                connection,
                events=EventStore(connection),
                now=lambda: NOW,
                worktree_identity=compute_git_worktree_identity,
            )
            barrier.wait()
            results[label] = packets.create(
                issue_id=issue_id,
                project_key=PROJECT,
                cell_id="cell-1",
                session_id="session-1",
                generation=1,
                model_tier="sonnet",
                effort="medium",
                allowed_files=("src/hermes_orchestrator/foo.py",),
                worktree=str(shared),
                red_test="tests/test_foo.py::test_red",
                verification=("uv run pytest tests/test_foo.py -q",),
                invariants="never touch bar.py",
                resource_note="single worker",
            )
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)
        finally:
            connection.close()

    thread_a = threading.Thread(target=run, args=("a", "INFRA-9772"))
    thread_b = threading.Thread(target=run, args=("b", "INFRA-9773"))
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=10)
    thread_b.join(timeout=10)

    assert not thread_a.is_alive()
    assert not thread_b.is_alive()
    assert not errors, errors
    assert set(results) == {"a", "b"}
    identities = {results["a"].worktree_identity, results["b"].worktree_identity}
    assert identities == {seed_a}

    verify = Database.open(db_path)
    try:
        rows = verify.execute(
            "SELECT packet_id, worktree_identity FROM subagent_packets "
            "WHERE issue_id IN ('INFRA-9772', 'INFRA-9773')"
        ).fetchall()
        assert len(rows) == 2
        assert all(row["worktree_identity"] == seed_a for row in rows)
        reseed_rows = verify.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded'"
        ).fetchall()
        assert len(reseed_rows) == 1
        assert json.loads(reseed_rows[0]["payload_json"])["source_rows"] == (
            ["worktree_leases:lease-INFRA-9770"]
        )
    finally:
        verify.close()
    assert not sidecar.exists()


def test_stale_sidecar_after_committed_event_removes_without_duplicate(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), required test (d):
    the reseed-evidence sidecar is deliberately left in place by
    WHICHEVER operation durably commits the ``identity_reseeded`` event
    for a given identity -- it never removes its own sidecar; cleanup is
    always deferred to the next operation that finds the identical
    checkout. Simulate exactly that steady state directly (a durably
    committed event for this identity already exists, and the sidecar
    is still sitting on disk, exactly as if a prior operation appended
    the event and the process then vanished before anything else
    touched the checkout) and prove the NEXT ordinary packet create
    finds it, appends no duplicate event, and is the one that finally
    removes the stale sidecar.

    Correction 34c0d70b (Sol packet 6): the prior operation's append is
    simulated through the production ``_append_identity_reseeded``
    itself, so the durable authority it now writes in the same
    transaction as the event -- the ``worktree_identity_reseeds``
    projection row (migration 0124) -- exists exactly as it would after
    a real committed reseed; a raw ``events`` insert alone is not a
    production path and no longer counts as "already journaled"."""

    shared = tmp_path / "stale-sidecar-shared"
    _init_repo(shared)
    identity = compute_git_worktree_identity(str(shared))

    marker_path = shared / ".git" / "hermes-worktree-identity"
    sidecar = Path(graph_lifecycle.reseed_evidence_path(str(marker_path)))
    sidecar.write_text(parse_worktree_identity(identity).value, encoding="utf-8")

    seed_issue(database, "INFRA-9780", state="in_development")
    seed_lease(
        database,
        issue_id="INFRA-9780",
        path=shared,
        worktree_identity=identity,
    )
    with database.transaction() as connection:
        assert graph_lifecycle._append_identity_reseeded(
            connection,
            event_type="subagent_packet.identity_reseeded",
            aggregate_type="subagent_packet",
            aggregate_id="pkt-prior-committed",
            path=str(shared),
            identity=identity,
            sources=["worktree_leases:lease-INFRA-9780"],
            dedupe_by_identity=True,
        )

    seed_issue(database, "INFRA-9781", state="in_development")
    packet = _production_packet(database, issue_id="INFRA-9781", worktree=str(shared))
    assert packet.worktree_identity == identity

    reseed_rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded'"
    ).fetchall()
    assert len(reseed_rows) == 1
    assert json.loads(reseed_rows[0]["payload_json"])["source_rows"] == [
        "worktree_leases:lease-INFRA-9780"
    ]
    assert not sidecar.exists()


def test_conflicting_durable_identities_refuse_a_fresh_mint_with_zero_writes(
    database: Database, tmp_path: Path
) -> None:
    """Correction 4bb79c5b (Sol packet 1, critical): when MORE THAN ONE
    distinct durable ``wt:phys:`` identity is still live for a
    checkout's own realpath, a write boundary about to mint a FRESH
    marker for that checkout refuses typed
    (``worktree_identity_unprovable``), with ZERO writes, rather than
    mint a THIRD identity and compound an already-inconsistent durable
    state."""

    fresh = tmp_path / "conflict-dir"
    fresh.mkdir()

    seed_lease(
        database,
        issue_id="INFRA-9710",
        path=fresh,
        worktree_identity="wt:phys:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    )
    seed_packet(
        database,
        "pkt-conflict-1",
        issue_id="INFRA-9711",
        state="planned",
        worktree=str(fresh),
        worktree_identity="wt:phys:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    )

    seed_issue(database, "INFRA-9712", state="in_development")
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
    )
    with pytest.raises(PacketRefused, match="worktree_identity_unprovable") as excinfo:
        packets.create(
            issue_id="INFRA-9712",
            project_key=PROJECT,
            cell_id="cell-1",
            session_id="session-1",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree=str(fresh),
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
    assert excinfo.value.code == "worktree_identity_unprovable"

    assert (
        database.execute(
            "SELECT COUNT(*) FROM subagent_packets WHERE issue_id = 'INFRA-9712'"
        ).fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'subagent_packet'"
        ).fetchone()[0]
        == 0
    )
    # Zero writes to the filesystem either: no marker minted while
    # refusing.
    assert not (fresh / ".hermes-worktree-identity").exists()

    # Retrying does not create a second durable identity either -- the
    # conflict is still there, so it refuses again identically.
    with pytest.raises(PacketRefused, match="worktree_identity_unprovable") as excinfo2:
        packets.create(
            issue_id="INFRA-9712",
            project_key=PROJECT,
            cell_id="cell-1",
            session_id="session-1",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree=str(fresh),
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
    assert excinfo2.value.code == "worktree_identity_unprovable"


def test_competing_marker_installed_during_seed_race_never_commits_split_identity(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 3f756037 (Sol packet 1, critical), Sol's own exact
    reproduction through the PRODUCTION ``SubagentPackets.create`` write
    boundary: a live lease durably names identity A for a git checkout
    whose OWN identity marker was removed (the documented historical-
    marker recovery, exactly as in
    ``test_durable_reconciliation_seeds_a_fresh_packet_from_a_live_lease``
    above). While ``create`` is minting a fresh marker seeded from A, a
    competing writer's ``os.link`` wins the race and installs a
    DIFFERENT value B first -- the first ``create`` attempt refuses
    typed (``_DurableWorktreeIdentitySeedRaceLost``, preserved verbatim
    through the git wrapper), with ZERO writes. B now sits on disk.
    Retrying ``create`` -- BEFORE this correction, the existing-marker
    fast path returned B unconditionally, never comparing it to the
    still-live durable seed A, committing the new packet under B (split
    identity, zero reseed events). Now the retry ALSO refuses typed
    (``_DurableWorktreeIdentitySeedMismatch``), with zero writes, so B
    is NEVER committed under any row."""

    shared = tmp_path / "race-checkout"
    _init_repo(shared)

    seed_issue(database, "INFRA-9730", state="in_development")
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: "lease-race-1",
        worktree_identity=compute_git_worktree_identity,
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-9730",
            repo_path=str(tmp_path),
            path=str(shared),
            branch="feature/infra-9730",
            remote="origin",
        )
    )
    original_identity = lease.worktree_identity
    assert parse_worktree_identity(original_identity).kind == "phys"

    # The documented recovery: this checkout's OWN marker is deleted --
    # the lease is still live, still naming ITS ORIGINAL identity.
    marker_path = shared / ".git" / "hermes-worktree-identity"
    marker_path.unlink()
    assert not marker_path.exists()

    seed_issue(database, "INFRA-9731", state="in_development")
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )

    def racing_link(src: str, dst: str) -> None:
        # A competing, non-seed-aware writer installs a DIFFERENT value
        # first -- this call's own install loses the race exactly like
        # a real ``os.link`` would.
        Path(dst).write_text("bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", encoding="utf-8")
        raise FileExistsError()

    monkeypatch.setattr(graph_lifecycle.os, "link", racing_link)

    create_kwargs = dict(
        project_key=PROJECT,
        cell_id="cell-1",
        session_id="session-1",
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree=str(shared),
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )

    with pytest.raises(PacketRefused, match="worktree_identity_unprovable") as first:
        packets.create(issue_id="INFRA-9731", **create_kwargs)
    # The git wrapper must preserve the race-lost refusal verbatim,
    # never rewrite it into the unrelated "administrative directory is
    # unreachable" wording.
    assert "administrative directory is unreachable" not in str(first.value)
    assert (
        database.execute(
            "SELECT COUNT(*) FROM subagent_packets WHERE issue_id = 'INFRA-9731'"
        ).fetchone()[0]
        == 0
    )

    monkeypatch.undo()
    installed_b = marker_path.read_text(encoding="utf-8").strip()
    assert installed_b == "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"

    # Retry: the existing (competing-writer-installed) marker B must
    # never be silently read back and committed -- the lease's own
    # durable identity is still A.
    with pytest.raises(PacketRefused, match="worktree_identity_unprovable"):
        packets.create(issue_id="INFRA-9731", **create_kwargs)
    assert (
        database.execute(
            "SELECT COUNT(*) FROM subagent_packets WHERE issue_id = 'INFRA-9731'"
        ).fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'subagent_packet'"
        ).fetchone()[0]
        == 0
    )
    # The marker on disk is untouched by the refused retry -- still B,
    # never silently reconciled back onto A as a side effect of a read.
    assert marker_path.read_text(encoding="utf-8").strip() == installed_b
    # The lease itself is unaffected either way.
    assert (
        database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE lease_id = ?",
            (lease.lease_id,),
        ).fetchone()[0]
        == original_identity
    )


def test_durable_seed_lookup_keyed_path_reconciles_symlink_and_dot_segment_aliases(
    database, tmp_path
):
    """Correction 3f756037 (Sol packet 2, important): the indexed
    ``checkout_key`` lookup must keep the identical alias/symlink/dot-
    segment equality the old per-row realpath comparison gave -- a
    live row's own ``checkout_key`` (its realpath, computed once at ITS
    write boundary) and a LATER candidate spelled through a symlink
    alias or a path with dot-segments both canonicalize to the
    identical stored key, so the durable seed is still found."""

    real_lane = tmp_path / "real-lane"
    real_lane.mkdir()
    alias = tmp_path / "alias-lane"
    alias.symlink_to(real_lane, target_is_directory=True)
    dot_segment_path = str(tmp_path / "alias-lane" / ".." / "real-lane")

    seed_a = format_phys_worktree_identity("44444444444444444444444444444444")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, "
            "updated_at, worktree_identity, checkout_key) VALUES "
            "('lease-alias-1', ?, 'INFRA-9750', ?, ?, 'feature/x', "
            "'origin', 'active', ?, ?, ?, ?)",
            (
                PROJECT,
                str(tmp_path),
                # Stored via the ALIAS spelling -- its OWN checkout_key
                # is still the shared realpath.
                str(alias),
                NOW.isoformat(),
                NOW.isoformat(),
                seed_a,
                os.path.realpath(str(alias)),
            ),
        )

    with database.transaction() as connection:
        via_real = graph_lifecycle.resolve_durable_worktree_identity_seed_in(
            connection, str(real_lane)
        )
        via_dot_segment = graph_lifecycle.resolve_durable_worktree_identity_seed_in(
            connection, dot_segment_path
        )
    assert via_real.identity == seed_a
    assert via_real.sources == ("worktree_leases:lease-alias-1",)
    assert via_dot_segment.identity == seed_a


def test_create_writer_transaction_realpath_and_vm_steps_bounded_by_unrelated_rows(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    """Correction 3f756037 (Sol packet 2, important) required test: the
    durable-seed lookup :meth:`SubagentPackets.create` consults on its
    own writer transaction used to scan EVERY live ``worktree_leases``/
    ``subagent_packets`` row across every project and call
    ``os.path.realpath`` once per row -- 10/1,000/5,000 unrelated,
    already-migrated (``checkout_key`` populated) live rows must NOT
    inflate either the SQLite VM-step count or the ``os.path.realpath``
    call count measured strictly between ``create``'s own ``BEGIN
    IMMEDIATE`` and ``COMMIT``, while the SAME-checkout candidate (a
    live lease at the identical path, also keyed) is still found and
    reconciled correctly."""

    def seed_and_measure(db_path, other_count, real_realpath):
        db = Database.open(db_path)
        try:
            with db.transaction() as connection:
                for i in range(other_count):
                    other_path = f"/other/unrelated-vmstep-{i:06d}"
                    connection.execute(
                        "INSERT INTO worktree_leases(lease_id, project_key, "
                        "issue_id, repo_path, path, branch, remote, state, "
                        "acquired_at, updated_at, worktree_identity, "
                        "checkout_key) VALUES (?, ?, ?, '/repo', ?, "
                        "'feature/x', 'origin', 'active', ?, ?, ?, ?)",
                        (
                            f"lease-other-vmstep-{i:06d}",
                            "other-project-vmstep",
                            f"OTHER-VMSTEP-{i:06d}",
                            other_path,
                            NOW.isoformat(),
                            NOW.isoformat(),
                            format_phys_worktree_identity(f"{i:032x}"),
                            other_path,
                        ),
                    )
            seed_issue(
                db, "TARGET-VMSTEP-KEY", state="in_development", project_key=PROJECT
            )
            lane = tmp_path / f"vmstep-key-target-{other_count}"
            lane.mkdir()
            target_identity = compute_worktree_identity(str(lane))
            with db.transaction() as connection:
                connection.execute(
                    "INSERT INTO worktree_leases(lease_id, project_key, "
                    "issue_id, repo_path, path, branch, remote, state, "
                    "acquired_at, updated_at, worktree_identity, "
                    "checkout_key) VALUES (?, ?, 'TARGET-VMSTEP-KEY', ?, ?, "
                    "'feature/x', 'origin', 'active', ?, ?, ?, ?)",
                    (
                        "lease-vmstep-target",
                        PROJECT,
                        str(tmp_path),
                        str(lane),
                        NOW.isoformat(),
                        NOW.isoformat(),
                        target_identity,
                        real_realpath(str(lane)),
                    ),
                )

            seed_issue(
                db, "TARGET-VMSTEP-PACKET", state="in_development", project_key=PROJECT
            )
            packets = SubagentPackets(
                db, events=EventStore(db), now=lambda: NOW,
                worktree_identity=compute_worktree_identity,
            )

            state = {"counting": False, "steps": 0, "realpath_calls": 0}

            def trace(sql: str) -> None:
                text = sql.strip().upper()
                if text.startswith("BEGIN IMMEDIATE"):
                    state["counting"] = True
                elif text.startswith("COMMIT") or text.startswith("ROLLBACK"):
                    state["counting"] = False

            def progress() -> int:
                if state["counting"]:
                    state["steps"] += 1
                return 0

            def counting_realpath(path):
                if state["counting"]:
                    state["realpath_calls"] += 1
                return real_realpath(path)

            db._connection.set_trace_callback(trace)
            db._connection.set_progress_handler(progress, 1)
            try:
                with monkeypatch.context() as ctx:
                    ctx.setattr(os.path, "realpath", counting_realpath)
                    packet = packets.create(
                        issue_id="TARGET-VMSTEP-PACKET",
                        project_key=PROJECT,
                        cell_id="cell-1",
                        session_id="session-1",
                        generation=1,
                        model_tier="sonnet",
                        effort="medium",
                        allowed_files=("src/hermes_orchestrator/foo.py",),
                        worktree=str(lane),
                        red_test="tests/test_foo.py::test_red",
                        verification=("uv run pytest tests/test_foo.py -q",),
                        invariants="never touch bar.py",
                        resource_note="single worker",
                    )
            finally:
                db._connection.set_progress_handler(None, 0)
                db._connection.set_trace_callback(None)
            assert packet.worktree_identity == target_identity
            return state["steps"], state["realpath_calls"]
        finally:
            db.close()

    real_realpath = os.path.realpath
    steps_10, real_10 = seed_and_measure(tmp_path / "vmstep-10.db", 10, real_realpath)
    steps_1000, real_1000 = seed_and_measure(
        tmp_path / "vmstep-1000.db", 1000, real_realpath
    )
    steps_5000, real_5000 = seed_and_measure(
        tmp_path / "vmstep-5000.db", 5000, real_realpath
    )

    assert steps_10 > 0
    assert real_10 > 0
    # Bounded: 500x more unrelated, already-keyed live rows (10 -> 5000)
    # does not inflate either count anywhere close to proportionally.
    assert steps_5000 < steps_10 * 5
    assert steps_1000 < steps_10 * 5
    assert real_5000 < real_10 * 5
    assert real_1000 < real_10 * 5


def test_compute_git_worktree_identity_seed_identity_reconciles_a_fresh_marker(
    tmp_path: Path,
) -> None:
    """Correction 4bb79c5b: ``seed_identity`` seeds a FRESH marker
    instead of an ungrounded new uuid, and ``on_identity_reseeded``
    fires exactly once with the result.

    Correction 45505909 (Sol packet 1, critical): that same fresh mint
    also durably records the reseed-evidence sidecar
    (:func:`graph_lifecycle.reseed_evidence_path`) BEFORE the marker
    install, naming the seed's raw uuid payload, and reports it through
    ``on_reseed_evidence`` too. As long as that sidecar is still
    present, a LATER call against the now-established marker keeps
    reporting reconciliation (this is the exact crash-recovery evidence
    a write boundary's retry, after a rolled-back row/event commit,
    depends on) -- only once the sidecar is actually removed (what the
    production write boundaries do immediately after they durably commit
    the reconciliation event) does a further ordinary read against the
    identical, unchanged seed become the silent no-op this test's
    previous shape (correction 4bb79c5b) described.

    Correction 3f756037 (Sol packet 1, critical): a LATER call against
    the now-established marker still consults ``seed_identity`` when
    one is given -- the durable seed check is authoritative for an
    EXISTING marker too, not only a fresh mint. A DIFFERENT seed means
    the marker on disk disagrees with the one durable identity now live
    for this checkout, and refuses typed
    (:class:`_DurableWorktreeIdentitySeedMismatch`) rather than silently
    ignoring it -- an existing marker is never accepted against a seed
    it disagrees with."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    seed = format_phys_worktree_identity("22222222222222222222222222222222")
    reseeded: list[str] = []
    evidence_paths: list[str] = []

    identity = compute_git_worktree_identity(
        str(repo),
        seed_identity=seed,
        on_identity_reseeded=reseeded.append,
        on_reseed_evidence=evidence_paths.append,
    )

    assert identity == seed
    assert reseeded == [seed]
    assert evidence_paths == [
        graph_lifecycle.reseed_evidence_path(
            str(repo / ".git" / "hermes-worktree-identity")
        )
    ]
    sidecar = Path(evidence_paths[0])
    assert sidecar.read_text(encoding="utf-8").strip() == (
        parse_worktree_identity(seed).value
    )

    # The sidecar is still present -- an ordinary later call against the
    # IDENTICAL seed keeps reporting the pending reconciliation evidence,
    # exactly the crash-recovery signal a write boundary's retry needs.
    reseeded.clear()
    evidence_paths.clear()
    again = compute_git_worktree_identity(
        str(repo),
        seed_identity=seed,
        on_identity_reseeded=reseeded.append,
        on_reseed_evidence=evidence_paths.append,
    )
    assert again == seed
    assert reseeded == [seed]
    assert evidence_paths == [str(sidecar)]

    # Simulate a write boundary that has durably committed the
    # reconciliation event and so removed the sidecar (correction
    # 45505909's own dedupe rule -- ``_append_identity_reseeded`` with
    # ``dedupe_by_identity=True``). A further ordinary read against the
    # identical seed is now the silent no-op re-read this seam always
    # gave a caller with no crash to recover from.
    sidecar.unlink()
    reseeded.clear()
    once_more = compute_git_worktree_identity(
        str(repo), seed_identity=seed, on_identity_reseeded=reseeded.append
    )
    assert once_more == seed
    assert reseeded == []
    assert not sidecar.exists()

    with pytest.raises(graph_lifecycle._DurableWorktreeIdentitySeedMismatch):
        compute_git_worktree_identity(
            str(repo),
            seed_identity=format_phys_worktree_identity(
                "33333333333333333333333333333333"
            ),
            on_identity_reseeded=reseeded.append,
        )
    assert reseeded == []
    # Zero writes on refusal: the marker still names the original seed,
    # and the mismatch never resurrects the sidecar.
    assert compute_git_worktree_identity(str(repo)) == seed
    assert not sidecar.exists()


def test_compute_git_worktree_identity_seed_conflict_refuses_zero_writes(
    tmp_path: Path,
) -> None:
    """Correction 4bb79c5b: more than one distinct durable identity for
    this checkout's own realpath refuses a fresh mint typed, with zero
    writes, naming every conflicting row."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    conflicts = (
        graph_lifecycle.DurableWorktreeIdentityMatch(
            identity="wt:phys:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            source="worktree_leases:lease-a",
        ),
        graph_lifecycle.DurableWorktreeIdentityMatch(
            identity="wt:phys:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            source="subagent_packets:pkt-b",
        ),
    )

    with pytest.raises(
        graph_lifecycle._DurableWorktreeIdentitySeedConflict,
        match="lease-a",
    ) as excinfo:
        compute_git_worktree_identity(str(repo), seed_conflict=conflicts)
    assert "pkt-b" in str(excinfo.value)
    assert not (repo / ".git" / "hermes-worktree-identity").exists()


def test_compute_git_worktree_identity_seed_conflict_refuses_an_existing_marker_too(
    tmp_path: Path,
) -> None:
    """Correction 3f756037 (Sol packet 1, critical): the EXACT bypass
    Sol's packet 1 found -- before this correction, ``seed_conflict``
    was only ever consulted when a FRESH marker was about to be minted
    (``would_mint_fresh``); a marker that already existed on disk (read
    through the ordinary fast path) skipped the conflict check
    entirely, so a retry after durable evidence became ambiguous (a
    second live row committed under a third identity in between) could
    silently read back whatever was already on disk. The conflict check
    is now authoritative for an EXISTING marker too."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    # An ordinary, unseeded mint -- the marker now exists on disk.
    established = compute_git_worktree_identity(str(repo))
    assert (repo / ".git" / "hermes-worktree-identity").exists()

    conflicts = (
        graph_lifecycle.DurableWorktreeIdentityMatch(
            identity="wt:phys:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            source="worktree_leases:lease-a",
        ),
        graph_lifecycle.DurableWorktreeIdentityMatch(
            identity="wt:phys:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            source="subagent_packets:pkt-b",
        ),
    )
    with pytest.raises(
        graph_lifecycle._DurableWorktreeIdentitySeedConflict, match="lease-a"
    ) as excinfo:
        compute_git_worktree_identity(str(repo), seed_conflict=conflicts)
    assert "pkt-b" in str(excinfo.value)
    # Zero writes on refusal: the pre-existing marker is untouched.
    assert compute_git_worktree_identity(str(repo)) == established


def test_compute_git_worktree_identity_existing_marker_seed_mismatch_refuses(
    tmp_path: Path,
) -> None:
    """Correction 3f756037 (Sol packet 1, critical), the exact
    reproduction: a competing, non-seed-aware writer already installed
    identity B on disk (an ordinary unseeded mint), while EXACTLY ONE
    durable ``wt:phys:`` identity A is still live elsewhere for this
    checkout's own path. The old existing-marker fast path returned B
    unconditionally, never comparing it to A -- silently committing a
    caller under a split identity with zero reseed events. This now
    refuses typed, with zero writes, and never downgrades to
    ``wt:legacy``."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    installed = compute_git_worktree_identity(str(repo))
    assert (repo / ".git" / "hermes-worktree-identity").exists()

    seed_a = format_phys_worktree_identity("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    assert installed != seed_a

    reseeded: list[str] = []
    with pytest.raises(
        graph_lifecycle._DurableWorktreeIdentitySeedMismatch, match=installed
    ) as excinfo:
        compute_git_worktree_identity(
            str(repo), seed_identity=seed_a, on_identity_reseeded=reseeded.append
        )
    assert seed_a in str(excinfo.value)
    assert reseeded == []
    # Zero writes on refusal: the pre-existing marker is untouched, the
    # checkout is never silently reclassified as `wt:legacy` either.
    assert compute_git_worktree_identity(str(repo)) == installed


def test_plain_to_git_seed_mismatch_installs_no_git_marker(tmp_path: Path) -> None:
    lane = tmp_path / "plain-to-git-mismatch"
    lane.mkdir()
    plain_identity = compute_worktree_identity(str(lane))
    _run_git(("init", "-q"), lane)
    durable_identity = format_phys_worktree_identity(
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    )
    assert plain_identity != durable_identity

    with pytest.raises(graph_lifecycle._DurableWorktreeIdentitySeedMismatch):
        compute_git_worktree_identity(str(lane), seed_identity=durable_identity)

    assert not (lane / ".git" / "hermes-worktree-identity").exists()
    assert compute_worktree_identity(str(lane)) == plain_identity


def test_plain_to_git_seed_mismatch_refuses_zero_writes_at_write_boundaries(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), case 1 -- exercised
    through the REAL ``SubagentPackets.create`` and
    ``WorktreeLeases.register_in`` write boundaries, never
    ``compute_git_worktree_identity`` directly: a checkout's reusable
    plain-directory root marker names identity B, while exactly ONE
    durable ``wt:phys:`` identity A is still live elsewhere for this
    checkout's own realpath (a still-active lease). The checkout then
    becomes a git repository (root marker untracked and never
    committed, so the plain-to-git migration is otherwise eligible).
    Both write boundaries must refuse typed with the durable seed
    validated BEFORE the marker could become the git marker: the
    git-dir marker is never installed, the root marker's bytes are
    never touched, and each boundary's own rows/events table is
    byte-for-byte unchanged (not just row-count-unchanged)."""

    lane = tmp_path / "plain-to-git-mismatch-boundary"
    lane.mkdir()

    seed_issue(database, "INFRA-9730", state="in_development")
    durable_leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: "lease-INFRA-9730",
        worktree_identity=compute_worktree_identity,
    )
    durable_lease = durable_leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-9730",
            repo_path=str(tmp_path),
            path=str(lane),
            branch="feature/infra-9730",
            remote="origin",
        )
    )
    seed_a = durable_lease.worktree_identity
    assert parse_worktree_identity(seed_a).kind == "phys"

    # Tamper the plain root marker to a DIFFERENT raw identity (B) --
    # e.g. a corrupted or manually recreated marker -- so it disagrees
    # with the durable seed (A) the still-active lease above names.
    root_marker = lane / ".hermes-worktree-identity"
    marker_b_raw = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    root_marker.write_text(marker_b_raw, encoding="utf-8")
    seed_b = format_phys_worktree_identity(marker_b_raw)
    assert seed_b != seed_a

    # Now a git repository, with the untracked, never-committed root
    # marker still eligible for the plain-to-git migration.
    _run_git(("init", "-q"), lane)
    _run_git(("config", "user.email", "sol@example.com"), lane)
    _run_git(("config", "user.name", "Sol"), lane)
    git_marker = lane / ".git" / "hermes-worktree-identity"
    assert not git_marker.exists()

    # -- Boundary 1: SubagentPackets.create -----------------------------
    packets_before = database.execute(
        "SELECT * FROM subagent_packets ORDER BY packet_id"
    ).fetchall()
    events_before = database.execute(
        "SELECT * FROM events ORDER BY event_id"
    ).fetchall()

    seed_issue(database, "INFRA-9731", state="in_development")
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    with pytest.raises(PacketRefused, match="worktree_identity_unprovable"):
        packets.create(
            issue_id="INFRA-9731",
            project_key=PROJECT,
            cell_id="cell-1",
            session_id="session-1",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree=str(lane),
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )

    packets_after = database.execute(
        "SELECT * FROM subagent_packets ORDER BY packet_id"
    ).fetchall()
    events_after = database.execute(
        "SELECT * FROM events ORDER BY event_id"
    ).fetchall()
    assert packets_after == packets_before
    assert events_after == events_before
    assert not git_marker.exists()
    assert root_marker.read_text(encoding="utf-8") == marker_b_raw

    # -- Boundary 2: WorktreeLeases.register_in --------------------------
    leases_before = database.execute(
        "SELECT * FROM worktree_leases ORDER BY lease_id"
    ).fetchall()
    events_before_2 = database.execute(
        "SELECT * FROM events ORDER BY event_id"
    ).fetchall()

    seed_issue(database, "INFRA-9732", state="in_development")
    second_leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: "lease-INFRA-9732",
        worktree_identity=compute_git_worktree_identity,
    )
    with pytest.raises(
        WorktreeIdentityUnprovableRefusal,
        match="worktree_identity_unprovable",
    ):
        second_leases.register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id="INFRA-9732",
                repo_path=str(tmp_path),
                path=str(lane),
                branch="feature/infra-9732",
                remote="origin",
            )
        )

    leases_after = database.execute(
        "SELECT * FROM worktree_leases ORDER BY lease_id"
    ).fetchall()
    events_after_2 = database.execute(
        "SELECT * FROM events ORDER BY event_id"
    ).fetchall()
    assert leases_after == leases_before
    assert events_after_2 == events_before_2
    assert not git_marker.exists()
    assert root_marker.read_text(encoding="utf-8") == marker_b_raw


def test_read_or_mint_identity_marker_seed_race_lost_refuses_typed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 4bb79c5b: when this call supplies ``seed_value`` for a
    marker that does not exist yet, and a racing writer's ``os.link``
    wins with a DIFFERENT value first, this refuses typed rather than
    silently accepting the winner's ungrounded value -- that racer
    never consulted (or consulted and disagreed with) the identical
    durable evidence this call already proved sound."""

    marker_path = tmp_path / "hermes-worktree-identity"

    def racing_link(src: str, dst: str) -> None:
        # A concurrent writer installs a DIFFERENT value, then this
        # call's own install loses the race exactly like a real
        # ``os.link`` would.
        Path(dst).write_text("racer-value", encoding="utf-8")
        raise FileExistsError()

    monkeypatch.setattr(graph_lifecycle.os, "link", racing_link)

    with pytest.raises(
        graph_lifecycle._DurableWorktreeIdentitySeedRaceLost,
        match="racing writer",
    ):
        graph_lifecycle._read_or_mint_identity_marker(
            str(marker_path), seed_value="seed-value"
        )


def test_compute_worktree_identity_preserves_seed_race_lost_through_git_wrapper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Correction 3f756037 (Sol packet 1, critical): on a git checkout,
    :func:`compute_worktree_identity`'s outer exception handling used to
    catch ONLY :class:`_DurableWorktreeIdentitySeedConflict` before its
    generic ``except WorktreeIdentityUnprovable`` -- which rewrites a
    genuine "not a git checkout"/"admin dir unreachable" failure --
    so :class:`_DurableWorktreeIdentitySeedRaceLost` fell through
    UNCAUGHT into that generic branch and was silently rewritten into
    the unrelated "git administrative directory is unreachable"
    wording, losing its own retry instructions. This asserts the
    ORIGINAL race-lost message (naming the racing writer) survives
    verbatim through :func:`compute_worktree_identity` -- the real
    write-boundary entry point -- not just through
    :func:`compute_git_worktree_identity` directly."""

    repo = tmp_path / "repo"
    _init_repo(repo)

    def racing_link(src: str, dst: str) -> None:
        Path(dst).write_text("racer-value", encoding="utf-8")
        raise FileExistsError()

    monkeypatch.setattr(graph_lifecycle.os, "link", racing_link)

    with pytest.raises(
        graph_lifecycle._DurableWorktreeIdentitySeedRaceLost,
        match="racing writer",
    ) as excinfo:
        compute_worktree_identity(
            str(repo),
            seed_identity=format_phys_worktree_identity(
                "cccccccccccccccccccccccccccccccc"
            ),
        )
    assert "administrative directory is unreachable" not in str(excinfo.value)


def test_compute_git_worktree_identity_refuses_operational_failure_zero_writes(
    tmp_path: Path,
) -> None:
    """Correction 1b5bd510 (Sol packet 1, critical finding 2, required
    test): when ``git ls-files`` fails OPERATIONALLY (a corrupted
    index) rather than cleanly proving the root marker untracked --
    while ``git rev-parse --git-dir`` still succeeds and the copied
    marker file still exists on disk -- this refuses typed
    (``worktree_identity_unprovable``) with zero writes, never treating
    the failure as proof of safety the way the prior implementation
    folded every nonzero ``git ls-files`` exit into "untracked"."""

    checkout = tmp_path / "corrupt-index"
    checkout.mkdir()
    compute_worktree_identity(str(checkout))
    assert (checkout / ".hermes-worktree-identity").exists()

    _init_repo_bare_no_commit(checkout)
    _run_git(("add", "-A"), checkout)
    _run_git(("commit", "-q", "-m", "seed"), checkout)
    _run_git(("rm", "--cached", ".hermes-worktree-identity"), checkout)
    # The marker is untracked right now (proven), but its history still
    # names a commit that added it -- irrelevant here: the corrupted
    # index below must be caught BEFORE the history check ever runs.
    assert (checkout / ".hermes-worktree-identity").exists()

    # `git rev-parse --git-dir` never reads the index, so it still
    # succeeds; `git ls-files` does read it and fails operationally.
    (checkout / ".git" / "index").write_bytes(b"not a real index")
    from hermes_orchestrator.graph_lifecycle import _git_rev_parse

    assert _git_rev_parse(str(checkout), "--git-dir") is not None

    with pytest.raises(
        WorktreeIdentityUnprovable, match="failed operationally"
    ) as excinfo:
        compute_git_worktree_identity(str(checkout))
    assert "ls-files" in str(excinfo.value)
    with pytest.raises(WorktreeIdentityUnprovable, match="failed operationally"):
        compute_worktree_identity(str(checkout))

    # Zero writes: neither the gitdir marker nor any exclude entry is
    # ever installed while the refusal stands.
    assert not (checkout / ".git" / "hermes-worktree-identity").exists()
    exclude_path = checkout / ".git" / "info" / "exclude"
    if exclude_path.exists():
        assert "/.hermes-worktree-identity" not in exclude_path.read_text(
            encoding="utf-8"
        ).splitlines()


def test_root_marker_index_probe_uses_stable_git_diagnostics(monkeypatch) -> None:
    """The clean no-match proof must not depend on the process locale."""

    monkeypatch.setenv("LC_ALL", "fr_FR.UTF-8")

    def run(args, **kwargs):
        assert kwargs["env"]["LC_ALL"] == "C"
        return subprocess.CompletedProcess(
            args, 1, stderr="did not match any file(s) known to git"
        )

    monkeypatch.setattr(graph_lifecycle.subprocess, "run", run)
    assert (
        graph_lifecycle._root_marker_ls_files_state("/checkout")
        == graph_lifecycle._ROOT_MARKER_UNTRACKED
    )


def test_register_and_create_converge_on_one_identity_across_relative_spellings(
    database, tmp_path, monkeypatch
) -> None:
    """Finding 9 (pre-submission critique, correction 18656c91):
    ``compute_git_worktree_identity`` resolves ``git rev-parse
    --git-dir`` to a real, absolute path (:func:`_git_rev_parse`), so a
    relative or dot-segment spelling of the identical checkout,
    submitted from a DIFFERENT process working directory each time,
    converges on the SAME ``wt:phys:`` identity at both write boundaries
    -- ``WorktreeLeases.register`` and ``SubagentPackets.create`` --
    never a second one for what is still the same physical checkout."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "conv-lane", "feature/conv")
    canonical_identity = compute_git_worktree_identity(str(lane))

    nested = tmp_path / "elsewhere" / "deeper"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    relative_dotted = os.path.join("..", "..", "conv-lane", ".", "..", "conv-lane")

    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=PROJECT,
            issue_id="INFRA-1350",
            repo_path=str(repo),
            path=relative_dotted,
            branch="feature/conv",
            remote="origin",
        )
    )
    assert lease.worktree_identity == canonical_identity

    monkeypatch.chdir(tmp_path)
    seed_issue(database, "INFRA-1351", state="in_development")
    packet = _production_packet(
        database, issue_id="INFRA-1351", worktree=os.path.join(".", "conv-lane")
    )
    assert packet.worktree_identity == canonical_identity


def test_compute_git_worktree_identity_concurrent_mint_converges_on_one_value(
    tmp_path: Path,
) -> None:
    """Correction 18656c91: racing callers minting the identity marker
    for the SAME fresh git checkout converge on one identical value."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    results: list[str] = []
    lock = threading.Lock()

    def worker() -> None:
        value = compute_git_worktree_identity(str(repo))
        with lock:
            results.append(value)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 8
    assert len(set(results)) == 1


def test_compute_git_worktree_identity_differs_across_repos(tmp_path: Path) -> None:
    repo_one = tmp_path / "repo-one"
    repo_two = tmp_path / "repo-two"
    _init_repo(repo_one)
    _init_repo(repo_two)
    assert compute_git_worktree_identity(str(repo_one)) != (
        compute_git_worktree_identity(str(repo_two))
    )


def test_compute_git_worktree_identity_rejects_non_git_directory(
    tmp_path: Path,
) -> None:
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    with pytest.raises(WorktreeIdentityUnprovable):
        compute_git_worktree_identity(str(plain))


def test_worktree_identities_equal_matrix(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    git_identity = compute_git_worktree_identity(str(repo))
    other_repo = tmp_path / "other-repo"
    _init_repo(other_repo)
    other_git_identity = compute_git_worktree_identity(str(other_repo))

    issue_a = format_issue_worktree_identity("INFRA-1")
    issue_a_again = "worktree:INFRA-1"  # raw compatibility spelling
    issue_b = format_issue_worktree_identity("INFRA-2")
    legacy_a = format_legacy_worktree_identity("lease-1")
    # Same row id as legacy_a -- still unprovable, never equal.
    legacy_b = format_legacy_worktree_identity("lease-1")
    path_legacy = "worktree:/some/path"

    # Same kind, same value -> equal, including the raw/typed issue spelling.
    assert worktree_identities_equal(git_identity, git_identity) is True
    assert worktree_identities_equal(issue_a, issue_a_again) is True
    assert worktree_identities_equal(issue_a_again, issue_a) is True

    # Same kind, different value -> not equal.
    assert worktree_identities_equal(git_identity, other_git_identity) is False
    assert worktree_identities_equal(issue_a, issue_b) is False

    # Different kind -> never coerced through path canonicalization or
    # otherwise treated as equal, even when one side is issue-shaped.
    assert worktree_identities_equal(issue_a, path_legacy) is False
    assert worktree_identities_equal(issue_a, git_identity) is False
    assert worktree_identities_equal(git_identity, path_legacy) is False

    # A legacy identity is NEVER provably equal (or unequal) to anything,
    # including another legacy identity for the identical row id.
    for other in (git_identity, issue_a, path_legacy, legacy_b):
        with pytest.raises(WorktreeIdentityUnprovable):
            worktree_identities_equal(legacy_a, other)
        with pytest.raises(WorktreeIdentityUnprovable):
            worktree_identities_equal(other, legacy_a)


# --------------------------------------------------------------------------
# INFRA-371 correction db630835 (storage half): resource transfer after
# alias deletion, the synthetic-marker end-to-end case, and the
# compatibility treatment of pre-correction rows.
# --------------------------------------------------------------------------


def test_transfer_after_alias_deletion_single_ownership_replay_and_stale_revision(
    database, tmp_path
):
    """Required test 2 (transfer_resources): the source holds the typed
    identity of a real checkout; a THIRD issue's packet planned at a
    symlink alias of that checkout (production ``create``) refuses the
    transfer typed with zero writes -- after the alias is unlinked too;
    once that packet settles the transfer commits exactly once, an
    exact replay returns the same receipt with no new event, a stale
    revision refuses with zero writes, and after the checkout itself is
    removed the destination's ownership is still the one that decides
    a renewal by a fourth node."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "xfer-lane", "feature/xfer")
    alias = tmp_path / "xfer-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    identity = compute_git_worktree_identity(str(lane))

    seed_binding(
        database,
        node="roadmap:xfer-src",
        issue="INFRA-1320",
        claims=[identity],
        state="in_development",
    )
    seed_binding(database, node="roadmap:xfer-dst", issue="INFRA-1321", claims=[])
    seed_issue(database, "INFRA-1322", state="in_development")
    packet = _production_packet(database, issue_id="INFRA-1322", worktree=str(alias))
    _set_packet_state(database, packet.packet_id, "reserved")
    alias.unlink()

    def transfer(*, source_revision=1, destination_revision=1):
        return transfer_resources(
            database,
            project_key=PROJECT,
            source_node="roadmap:xfer-src",
            destination_node="roadmap:xfer-dst",
            resources=[identity],
            expected_source_revision=source_revision,
            expected_destination_revision=destination_revision,
            expected_source_owner="issue:INFRA-1320",
            by="lead",
            now=NOW,
        )

    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    source_before = binding_row(database, "roadmap:xfer-src")
    destination_before = binding_row(database, "roadmap:xfer-dst")
    with pytest.raises(ResourceTransferRefused) as excinfo:
        transfer()
    assert excinfo.value.reason == "conflicting_reservation"
    assert packet.packet_id in excinfo.value.detail
    assert binding_row(database, "roadmap:xfer-src") == source_before
    assert binding_row(database, "roadmap:xfer-dst") == destination_before
    assert (
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_before
    )

    _set_packet_state(database, packet.packet_id, "accepted")
    receipt = transfer()
    assert receipt.replayed is False
    assert held_claims(database, "roadmap:xfer-src") == []
    assert held_claims(database, "roadmap:xfer-dst") == [identity]
    events_after = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    assert events_after == events_before + 1

    replayed = transfer()
    assert replayed.replayed is True
    assert replayed.transfer_id == receipt.transfer_id
    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_after

    with pytest.raises(ResourceTransferRefused) as stale:
        transfer(source_revision=1, destination_revision=2)
    assert stale.value.reason == "stale_source_revision"
    assert binding_row(database, "roadmap:xfer-src")["revision"] == 2
    assert binding_row(database, "roadmap:xfer-dst")["revision"] == 2
    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == events_after

    # The checkout itself is gone now: ownership is still exactly the
    # destination's, by stored identity, for every later comparison.
    _run_git(("worktree", "remove", "--force", str(lane)), repo)
    seed_binding(database, node="roadmap:xfer-fourth", issue="INFRA-1323", claims=[])
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:xfer-fourth",
        project_key=PROJECT,
        title="INFRA-1323",
        issue_id="INFRA-1323",
        claims=[identity],
    )
    with pytest.raises(BindingClaimOverlap) as overlap:
        bind_node(
            database,
            node_id="roadmap:xfer-fourth",
            execution_node="issue:INFRA-1323",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert overlap.value.reason == "claim_overlap_with_other_binding"
    assert overlap.value.resources == (identity,)
    assert held_claims(database, "roadmap:xfer-dst") == [identity]


def test_build_graph_synthetic_marker_stays_disjoint_from_a_checkout_named_like_it(
    database, tmp_path
):
    """Required test 3, end to end through ``build_graph``: a real
    checkout whose directory is named exactly like an issue key
    (``INFRA-9``) is held by a running packet; a bound roadmap node
    declaring the synthetic marker ``worktree:INFRA-9`` is stored and
    compared as ``wt:issue:INFRA-9`` -- never resolved as a path -- so
    it stays disjoint from that packet, while a node naming the
    packet's EXACT stored path collides through the stored identity."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "INFRA-9", "feature/nine")
    seed_issue(database, "INFRA-9", state="queued")
    seed_issue(database, "INFRA-10", state="in_development")
    # INFRA-371 correction 34c0d70b (packet 4): planned while the path
    # holder first-binds the packet's exact stored path (a reserved
    # packet would refuse that first bind typed), then reserved.
    seed_packet(
        database,
        "packet-named-like-issue",
        issue_id="INFRA-10",
        state="planned",
        allowed_files=["src/nine.py"],
        worktree=str(lane),
        worktree_identity=compute_git_worktree_identity(str(lane)),
    )
    seed_binding(
        database,
        node="roadmap:marker-holder",
        issue="INFRA-11",
        claims=["worktree:INFRA-9"],
    )
    seed_binding(
        database,
        node="roadmap:path-holder",
        issue="INFRA-12",
        claims=[f"worktree:{lane}"],
    )
    _set_packet_state(database, "packet-named-like-issue", "reserved")
    assert held_claims(database, "roadmap:marker-holder") == ["wt:issue:INFRA-9"]
    assert held_claims(database, "roadmap:path-holder") == [
        compute_git_worktree_identity(str(lane))
    ]

    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    nodes = {node.node_id: node for node in graph.nodes}
    marker = nodes["roadmap:marker-holder"]
    assert marker.claims == ("wt:issue:INFRA-9",)
    assert marker.dispatch_eligible is True
    assert marker.parked_reason is None
    path_holder = nodes["roadmap:path-holder"]
    assert path_holder.dispatch_eligible is False
    assert path_holder.parked_reason == (
        "worktree conflict with running packet packet-n"
    )


def _seed_raw_roadmap_binding(
    database, *, node_id: str, issue_id: str, raw_claims: list[str], issue_state: str
) -> None:
    """A PRE-CORRECTION ``work_nodes`` row and its ``work_node_bindings``
    row, both holding RAW ``worktree:<path>`` claim text -- written with
    plain SQL, exactly as the pre-0116 writers left them."""

    seed_issue(database, issue_id, state=issue_state)
    claims_json = json.dumps(raw_claims, separators=(",", ":"))
    pending = claims_worktree_pending(raw_claims)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, claims_worktree_pending, parked_reason, "
            "created_at, updated_at) "
            "VALUES (?, 1, ?, 'roadmap', ?, ?, NULL, 1, 0, 'planned', NULL, ?, "
            "?, NULL, ?, ?)",
            (node_id, PROJECT, issue_id, node_id, claims_json, pending,
             NOW.isoformat(), NOW.isoformat()),
        )
        node = connection.execute(
            "SELECT * FROM work_nodes WHERE node_id=?", (node_id,)
        ).fetchone()
        connection.execute(
            "INSERT INTO work_node_bindings(node_id, execution_node, "
            "completion_json, revision, updated_at, scope_hash, claims_json, "
            "claims_worktree_pending) "
            "VALUES (?, ?, ?, 1, ?, ?, ?, ?)",
            (
                node_id,
                f"issue:{issue_id}",
                json.dumps({"kind": "manual"}, sort_keys=True, separators=(",", ":")),
                NOW.isoformat(),
                scope_hash(node),
                claims_json,
                pending,
            ),
        )


def test_pre_correction_lease_and_packet_rows_backfill_deterministically(
    database, tmp_path
):
    """Required test 4 (worktree_leases / subagent_packets rows): rows
    written before migration 0116 carry ``worktree_identity IS NULL``.
    Correction 18656c91 (P2/P3): a graph READ never backfills any more
    (``build_graph`` is a pure read) -- the explicit, standalone
    :func:`~hermes_orchestrator.graph_lifecycle.backfill_worktree_identities`
    maintenance call backfills them ONCE: a path that is still a git
    checkout gets its real ``wt:phys:`` identity (identical across a
    lease and a packet at the same checkout); an existing but non-git
    directory gets a typed ``wt:phys:<uuid>`` identity minted into its
    own marker file; only a path
    that does not exist at all gets ``wt:legacy:<row id>`` -- the
    fundamentally unprovable marker, since backfill has no filesystem
    evidence left to capture for it. A second backfill call -- and a
    read after the checkout is removed, and a read after
    ``Database.close``/``open`` -- writes nothing and answers
    identically."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "compat-lane", "feature/compat")
    plain = tmp_path / "plain-dir"
    plain.mkdir()
    seed_issue(database, "INFRA-1500", state="in_development")
    seed_issue(database, "INFRA-1501", state="in_development")
    seed_lease(database, issue_id="INFRA-1500", path=lane, worktree_identity=None)
    seed_lease(database, issue_id="INFRA-1501", path=plain, worktree_identity=None)
    seed_issue(database, "INFRA-1502", state="in_development")
    seed_packet(
        database,
        "compat-packet",
        issue_id="INFRA-1502",
        state="reserved",
        worktree=str(lane),
        worktree_identity=None,
    )
    seed_issue(database, "INFRA-1503", state="in_development")
    seed_packet(
        database,
        "compat-packet-gone",
        issue_id="INFRA-1503",
        state="planned",
        worktree=str(tmp_path / "never-existed"),
        worktree_identity=None,
    )

    def identities() -> dict[str, str | None]:
        rows = {}
        for row in database.execute(
            "SELECT lease_id AS id, worktree_identity FROM worktree_leases"
        ).fetchall():
            rows[str(row["id"])] = row["worktree_identity"]
        for row in database.execute(
            "SELECT packet_id AS id, worktree_identity FROM subagent_packets"
        ).fetchall():
            rows[str(row["id"])] = row["worktree_identity"]
        return rows

    assert set(identities().values()) == {None}
    expected = compute_git_worktree_identity(str(lane))
    # Correction 18656c91: there is no independent formula for a plain
    # directory's minted identity any more -- capture it by calling the
    # real write-boundary seam once; ``build_graph``'s own backfill below
    # reads back the identical, already-minted marker rather than
    # re-minting.
    expected_plain = compute_worktree_identity(str(plain))

    backfill_worktree_identities(database, PROJECT)
    first = identities()
    assert first == {
        "lease-INFRA-1500": expected,
        "lease-INFRA-1501": expected_plain,
        "compat-packet": expected,
        "compat-packet-gone": "wt:legacy:compat-packet-gone",
    }

    # A graph READ never backfills at all any more (correction 18656c91
    # P2/P3) -- proven trivially here (zero writes either way) -- so the
    # meaningful idempotency proof is on the explicit backfill call
    # itself: a replay, and a replay after the checkout is removed
    # (nothing left to recompute from), both write nothing and answer
    # identically.
    changes_before = database._connection.total_changes
    build_graph(database, PROJECT, now=NOW, slot_limit=6)
    assert database._connection.total_changes == changes_before
    assert backfill_worktree_identities(database, PROJECT) == 0
    assert database._connection.total_changes == changes_before
    _run_git(("worktree", "remove", "--force", str(lane)), repo)
    assert backfill_worktree_identities(database, PROJECT) == 0
    build_graph(database, PROJECT, now=NOW, slot_limit=6)
    assert database._connection.total_changes == changes_before
    assert identities() == first

    database.close()
    reopened = Database.open(database.path)
    try:
        graph = build_graph(reopened, PROJECT, now=NOW, slot_limit=6)
        assert {
            str(row["lease_id"]): row["worktree_identity"]
            for row in reopened.execute(
                "SELECT lease_id, worktree_identity FROM worktree_leases"
            ).fetchall()
        } == {k: v for k, v in first.items() if k.startswith("lease-")}
        nodes = {node.node_id: node for node in graph.nodes}
        # The provable lease and packet now share one stored identity.
        assert expected in nodes["issue:INFRA-1500"].claims
        assert expected in nodes["packet:compat-packet"].claims
        # The unprovable planned packet is parked typed, never eligible.
        gone = nodes["packet:compat-packet-gone"]
        assert gone.dispatch_eligible is False
        assert gone.parked_reason.startswith("worktree_identity_unprovable")
    finally:
        reopened.close()


def test_pre_correction_raw_claims_resolve_through_rows_or_refuse_typed(
    database, tmp_path
):
    """Required test 4 (work_nodes / work_node_bindings rows). Correction
    97071647 (P2): a raw ``worktree:<path>`` claim in a pre-correction
    node/binding row is NEVER resolved against whichever lease/packet
    rows happen to be live at read time any more -- ``build_graph`` (and
    every other ownership decision over an EXISTING stored row) answers
    that row's own stable ``wt:legacy:<node_id>``, whether or not a
    provable lease sits at the identical path text, until the durable,
    historical-evidence conversion (:func:`repair_worktree_identities`,
    not exercised by a plain read) has rewritten the row. Two nodes with
    even byte-identical raw claim text never silently match each other
    either, since the fallback is keyed by the CLAIMING row's own id. On
    WRITE, a genuinely fresh declaration (``WorkGraphStore.upsert_node``)
    is still proven against CURRENT live evidence and durably converted;
    a raw path naming no provable row refuses typed with zero writes."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "raw-lane", "feature/raw")
    plain = tmp_path / "plain-dir"
    plain.mkdir()
    seed_lease(database, issue_id="INFRA-1510", path=lane, worktree_identity=None)
    seed_lease(database, issue_id="INFRA-1511", path=plain, worktree_identity=None)
    seed_issue(database, "INFRA-1512", state="in_development")
    seed_packet(
        database,
        "raw-holder-packet",
        issue_id="INFRA-1512",
        state="reserved",
        allowed_files=["src/raw.py"],
        worktree=str(lane),
        worktree_identity=None,
    )
    _seed_raw_roadmap_binding(
        database,
        node_id="roadmap:raw-provable",
        issue_id="INFRA-1513",
        raw_claims=[f"worktree:{lane}"],
        issue_state="queued",
    )
    _seed_raw_roadmap_binding(
        database,
        node_id="roadmap:raw-unprovable-a",
        issue_id="INFRA-1514",
        raw_claims=["worktree:/nowhere/lane"],
        issue_state="queued",
    )
    _seed_raw_roadmap_binding(
        database,
        node_id="roadmap:raw-unprovable-b",
        issue_id="INFRA-1515",
        raw_claims=["worktree:/nowhere/lane"],
        issue_state="queued",
    )
    _seed_raw_roadmap_binding(
        database,
        node_id="roadmap:raw-plain-lease",
        issue_id="INFRA-1516",
        raw_claims=[f"worktree:{plain}"],
        issue_state="queued",
    )
    # Correction 18656c91 (P2/P3): a graph READ never backfills any more;
    # the explicit, standalone maintenance call gives the lease/packet
    # rows their durable typed identity BEFORE build_graph resolves the
    # raw ``worktree:<path>`` claims against them.
    backfill_worktree_identities(database, PROJECT)
    graph = build_graph(database, PROJECT, now=NOW, slot_limit=6)
    nodes = {node.node_id: node for node in graph.nodes}
    # Correction 97071647 (P2): EVERY one of these four nodes still
    # holds RAW, unconverted claim text -- ``build_graph`` never proves
    # any of them against the (already backfilled, provable) lease/
    # packet rows at read time any more, so ALL FOUR answer their own
    # stable ``wt:legacy:<node_id>`` and park unprovable, whether the
    # underlying path is a real git checkout (``raw-provable``), an
    # existing plain directory (``raw-plain-lease``) or genuinely gone
    # (``raw-unprovable-a``/``-b``) -- that filesystem distinction only
    # ever mattered for the OLD, retargeting-prone live lookup this
    # correction removes from the read side.
    for node_id in (
        "roadmap:raw-provable",
        "roadmap:raw-unprovable-a",
        "roadmap:raw-unprovable-b",
        "roadmap:raw-plain-lease",
    ):
        node = nodes[node_id]
        assert node.claims == (f"wt:legacy:{node_id}",)
        assert node.dispatch_eligible is False
        assert node.parked_reason.startswith("worktree_identity_unprovable")
        # Never a silent match against another node's byte-identical raw
        # claim text, nor against anything else -- each row's fallback
        # is keyed by its OWN node_id.
        assert "conflict with" not in node.parked_reason
    # The durable row was never rewritten by the read.
    assert json.loads(binding_row(database, "roadmap:raw-unprovable-a")[
        "claims_json"
    ])[0].startswith("worktree:")
    assert json.loads(binding_row(database, "roadmap:raw-plain-lease")[
        "claims_json"
    ])[0].startswith("worktree:")

    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    # Correction 97071647 (P2): a renewal declaring EXACTLY the scope
    # this binding already holds is a genuine replay -- the node's own
    # raw claim and the binding's own committed snapshot resolve to the
    # SAME stable ``wt:legacy:<node_id>`` (both read through the
    # identical row_id), so the identical-existing-binding short circuit
    # matches and this is a clean, zero-write no-op -- never a refusal,
    # since nothing about ownership is actually being asserted anew.
    node_id, issue_id = "roadmap:raw-unprovable-a", "INFRA-1514"
    before = binding_row(database, node_id)
    replay_unprovable = bind_node(
        database,
        node_id=node_id,
        execution_node=f"issue:{issue_id}",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert dict(replay_unprovable) == dict(before)
    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == (
        events_before
    )

    # A renewal that DOES change scope (the node's own claims_json grows
    # a second, never-duplicated claim, changing ``scope_hash``) no
    # longer matches the identical-binding short circuit, so it is
    # forced through the ordinary path -- which still refuses typed with
    # zero writes, both bindings' revisions retained, because the row's
    # OWN declared scope still carries its unprovable legacy claim.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_nodes SET claims_json = ? WHERE node_id = ?",
            (
                json.dumps(
                    ["worktree:/nowhere/lane", "file:src/extra.py"],
                    separators=(",", ":"),
                ),
                node_id,
            ),
        )
    before_scope_change = binding_row(database, node_id)
    with pytest.raises(BindingClaimOverlap) as excinfo:
        bind_node(
            database,
            node_id=node_id,
            execution_node=f"issue:{issue_id}",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert excinfo.value.reason == "worktree_identity_unprovable"
    assert binding_row(database, node_id) == before_scope_change
    assert binding_row(database, "roadmap:raw-unprovable-b")["revision"] == 1
    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == (
        events_before
    )

    # A renewal with an IDENTICAL execution_node/completion/scope is a
    # genuine replay of the still-held claim (the identical-existing-
    # binding short circuit above): it is a no-op, zero-write, and
    # returns the EXISTING row's raw claims_json untouched -- the still-
    # reserved packet's conflict is a live-holder question for a NEW
    # declaration, never re-examined on a pure replay of a binding that
    # already holds exactly what it declares.
    events_before_replay = database.execute("SELECT COUNT(*) FROM events").fetchone()[
        0
    ]
    replay = bind_node(
        database,
        node_id="roadmap:raw-provable",
        execution_node="issue:INFRA-1513",
        completion={"kind": "manual"},
        expected_revision=1,
        now=NOW,
    )
    assert json.loads(replay["claims_json"]) == [f"worktree:{lane}"]
    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == (
        events_before_replay
    )

    # A genuinely NEW declaration (the node's own scope changes, so the
    # identical-binding short circuit no longer applies) forces the
    # claim through the resolver on write. It refuses typed here --
    # ``worktree_identity_unprovable``, not a plain conflict -- because
    # this project ALSO holds two live, non-terminal ``wt:legacy:``
    # claims (``roadmap:raw-unprovable-a``/``-b`` above): a legacy
    # identity can never be proven equal to OR distinct from anything,
    # so ANY renewal declaring a worktree claim while an unprovable
    # holder is live anywhere in the project refuses, not only a
    # renewal naming the exact conflicting resource.
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:raw-provable",
        project_key=PROJECT,
        title="raw-provable-renamed",
        issue_id="INFRA-1513",
        claims=[f"worktree:{lane}"],
        state="planned",
    )
    events_before_new = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    with pytest.raises(BindingClaimOverlap) as overlap:
        bind_node(
            database,
            node_id="roadmap:raw-provable",
            execution_node="issue:INFRA-1513",
            completion={"kind": "manual"},
            expected_revision=1,
            now=NOW,
        )
    assert overlap.value.reason == "worktree_identity_unprovable"
    assert database.execute("SELECT COUNT(*) FROM events").fetchone()[0] == (
        events_before_new
    )

    # A new declaration naming an unprovable path is refused before
    # any write, typed.
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    nodes_before = database.execute("SELECT COUNT(*) FROM work_nodes").fetchone()[0]
    with pytest.raises(WorktreeIdentityUnprovable):
        store.upsert_node(
            node_id="roadmap:raw-new",
            project_key=PROJECT,
            title="new",
            issue_id="INFRA-1514",
            claims=["worktree:/nowhere/else"],
        )
    assert database.execute("SELECT COUNT(*) FROM work_nodes").fetchone()[0] == (
        nodes_before
    )


def test_transfer_against_an_unprovable_holder_refuses_typed_with_zero_writes(
    database, tmp_path
):
    """Required test 4 (transfer_resources): a reserved pre-correction
    packet whose path does not exist at all -- so backfill has no
    filesystem evidence left to capture, unlike an existing non-git
    directory, which now backfills to a provable ``wt:phys:`` identity
    -- would resolve to ``wt:legacy:``; a transfer of a provable identity
    cannot be proven distinct from it and refuses
    ``worktree_identity_unprovable`` -- both revisions retained, no
    transfer receipt event. Transferring a resource that itself resolves
    to nothing provable refuses the same way.

    Finding 4 (pre-submission critique, correction 18656c91):
    ``transfer_resources`` no longer pre-commits the compatibility
    backfill in its own transaction ahead of the real one -- the
    composed backfill inside ``transfer_resources_in`` shares the SAME
    transaction as the refusal below, so it rolls back with it. A
    refused transfer is zero writes, full stop: the holder's own
    ``worktree_identity`` column stays exactly as seeded (``NULL``), not
    durably converted to ``wt:legacy:`` as a side effect of a refusal."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "xfer-lane", "feature/xfer")
    gone = tmp_path / "never-existed"
    identity = compute_git_worktree_identity(str(lane))
    seed_binding(
        database,
        node="roadmap:unp-src",
        issue="INFRA-1520",
        claims=[identity],
        state="in_development",
    )
    seed_binding(database, node="roadmap:unp-dst", issue="INFRA-1521", claims=[])
    seed_issue(database, "INFRA-1522", state="in_development")
    seed_packet(
        database,
        "unprovable-holder",
        issue_id="INFRA-1522",
        state="reserved",
        worktree=str(gone),
        worktree_identity=None,
    )
    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    source_before = binding_row(database, "roadmap:unp-src")
    destination_before = binding_row(database, "roadmap:unp-dst")

    for resources in ([identity], ["worktree:/nowhere/lane"]):
        with pytest.raises(ResourceTransferRefused) as excinfo:
            transfer_resources(
                database,
                project_key=PROJECT,
                source_node="roadmap:unp-src",
                destination_node="roadmap:unp-dst",
                resources=resources,
                expected_source_revision=1,
                expected_destination_revision=1,
                expected_source_owner="issue:INFRA-1520",
                by="lead",
                now=NOW,
            )
        assert excinfo.value.reason == "worktree_identity_unprovable"
        assert binding_row(database, "roadmap:unp-src") == source_before
        assert binding_row(database, "roadmap:unp-dst") == destination_before
        assert (
            database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == events_before
        )
    assert (
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id=?",
            ("unprovable-holder",),
        ).fetchone()[0]
        is None
    )


# --- Sol correction 18656c91 (P1/P2/P3): resolver ambiguity, repo-root ------
# resolution, composition, and bounded repair ---------------------------------


def test_ambiguous_evidence_at_the_same_path_stays_legacy_and_refuses_typed(
    database,
):
    """Correction 18656c91 P1: ``WorktreeClaimResolver``'s old "newest row
    wins" lookup is removed. Two LIVE rows sharing the IDENTICAL stored
    path TEXT but carrying DIFFERENT identities leave that path
    AMBIGUOUS -- never resolved by picking either one arbitrarily. A raw
    ``worktree:<path>`` claim against it resolves to
    ``wt:legacy:<row_id>`` on read, and refuses typed
    (``worktree_identity_unprovable``) on write.

    ``worktree_leases`` itself enforces at most one LIVE lease per path
    (``worktree_leases_live_path_idx``), so the ambiguity is proven
    ACROSS the two evidence sources instead: a live lease and a live
    (reserved) packet sharing the identical path text under different
    identities -- exactly the "two live rows at the same path text with
    different identities" case the correction names."""

    seed_issue(database, "INFRA-9001", state="in_development")
    seed_issue(database, "INFRA-9002", state="in_development")
    shared_path = "/repo/shared-ambiguous-lane"
    seed_lease(
        database,
        issue_id="INFRA-9001",
        path=shared_path,
        worktree_identity="wt:phys:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    )
    seed_packet(
        database,
        "ambiguous-packet",
        issue_id="INFRA-9002",
        state="reserved",
        worktree=shared_path,
        worktree_identity="wt:phys:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    )

    with database.transaction() as connection:
        resolver = WorktreeClaimResolver(connection, PROJECT)
        assert (
            resolver.resolve(f"worktree:{shared_path}", row_id="probe-node")
            == "wt:legacy:probe-node"
        )
        with pytest.raises(WorktreeIdentityUnprovable):
            resolver.resolve_for_write(f"worktree:{shared_path}", row_id="probe-node")


def test_resolver_ignores_terminal_packet_rows_as_evidence(database, tmp_path):
    """Correction 18656c91 P1/P3: the resolver consults only LIVE/
    relevant rows -- a non-``reclaimed`` lease, a
    :data:`NON_TERMINAL_PACKET_STATES` packet. A TERMINAL packet
    (``accepted``, here) is never consulted as evidence even though it
    carries a provable, persisted identity: a raw claim matching its
    exact stored path text still resolves to the CLAIMING row's own
    ``wt:legacy:``, never the terminal packet's identity."""

    lane = tmp_path / "terminal-lane"
    lane.mkdir()
    seed_issue(database, "INFRA-9060", state="done")
    seed_packet(
        database,
        "terminal-packet",
        issue_id="INFRA-9060",
        state="accepted",
        worktree=str(lane),
    )

    with database.transaction() as connection:
        resolver = WorktreeClaimResolver(connection, PROJECT)
        assert (
            resolver.resolve(f"worktree:{lane}", row_id="probe-node")
            == "wt:legacy:probe-node"
        )


def test_relative_legacy_claim_resolves_via_recorded_project_root_from_any_cwd(
    database, tmp_path, monkeypatch
):
    """Correction 18656c91 P1 (write side only -- correction 97071647 P2
    removed the read-side ``resolve`` live lookup this test used to
    exercise; see :meth:`WorktreeClaimResolver.resolve_for_write`'s own
    docstring): a RELATIVE raw ``worktree:<path>`` claim being declared
    for a NEW write resolves only against the project's own durable
    repository root recorded in configuration (``project_teams.
    repo_path`` for its live team) -- never the process's current
    working directory. Resolving it from a completely unrelated cwd
    answers identically."""

    repo_root = tmp_path / "repo-root"
    repo_root.mkdir()
    lane = repo_root / "lane"
    lane.mkdir()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES (?, 1, 'ready', ?, 'main', ?, ?)",
            (PROJECT, str(repo_root), NOW.isoformat(), NOW.isoformat()),
        )
    seed_issue(database, "INFRA-9010", state="in_development")
    seed_lease(database, issue_id="INFRA-9010", path=lane)
    expected = text_worktree_identity(str(lane))

    elsewhere = tmp_path / "nowhere-near-the-repo"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    with database.transaction() as connection:
        resolver = WorktreeClaimResolver(connection, PROJECT)
        assert (
            resolver.resolve_for_write("worktree:lane", row_id="probe-node")
            == expected
        )
        # The read side never performs this live lookup at all -- an
        # UNCONVERTED raw claim always answers its own row's stable
        # ``wt:legacy:`` marker, regardless of the repo root or cwd.
        assert (
            resolver.resolve("worktree:lane", row_id="probe-node")
            == "wt:legacy:probe-node"
        )


def test_converted_claim_is_never_rederived_from_by_path_evidence_again(
    database, tmp_path
):
    """Correction 18656c91 P1: once a claim is durably converted to a
    typed identity (any ``wt:`` prefix), a later read never re-derives it
    from live lease/packet evidence -- even after that evidence
    disappears entirely."""

    seed_issue(database, "INFRA-9020", state="in_development")
    lane = tmp_path / "conv-lane"
    lane.mkdir()
    seed_lease(database, issue_id="INFRA-9020", path=lane)
    identity = text_worktree_identity(str(lane))

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    node = store.upsert_node(
        node_id="roadmap:conv",
        project_key=PROJECT,
        title="conv",
        claims=[f"worktree:{lane}"],
    )
    assert node.claims == (identity,)

    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM worktree_leases WHERE issue_id = 'INFRA-9020'"
        )
    with database.transaction() as connection:
        resolver = WorktreeClaimResolver(connection, PROJECT)
        stored_claim = json.loads(
            connection.execute(
                "SELECT claims_json FROM work_nodes WHERE node_id='roadmap:conv'"
            ).fetchone()["claims_json"]
        )[0]
        assert resolver.resolve(stored_claim, row_id="roadmap:conv") == identity


def test_build_graph_under_open_transaction_never_nests_begin_and_writes_nothing(
    database, tmp_path
):
    """Correction 18656c91 P2: ``build_graph`` never opens its own
    transaction any more -- a caller already holding one (a SAVEPOINT
    taken while none was open counts too, exactly as
    ``graph_snapshot``/the packet-admission savepoint compose it in
    production) never sees a nested ``BEGIN``, which SQLite refuses
    outright. A pre-correction NULL-identity row is read exactly as any
    other row -- falling back to its own ``wt:legacy:`` -- never
    backfilled as a side effect of this read."""

    seed_issue(database, "INFRA-9030", state="in_development")
    lane = tmp_path / "under-txn-lane"
    lane.mkdir()
    seed_lease(database, issue_id="INFRA-9030", path=lane, worktree_identity=None)

    connection = database._connection
    connection.execute("BEGIN IMMEDIATE")
    try:
        changes_before = connection.total_changes
        graph = build_graph(connection, PROJECT, now=NOW, slot_limit=6)
        assert connection.total_changes == changes_before
        assert (
            connection.execute(
                "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
                ("INFRA-9030",),
            ).fetchone()["worktree_identity"]
            is None
        )
        node = next(n for n in graph.nodes if n.node_id == "issue:INFRA-9030")
        assert "wt:legacy:lease-INFRA-9030" in node.claims
    finally:
        connection.execute("COMMIT")


def test_bind_node_in_legacy_claim_conversion_rolls_back_with_caller_transaction(
    database, tmp_path
):
    """Correction 18656c91 P2: ``bind_node_in``'s backfill of a
    pre-correction lease/packet row composes on the CALLER's own
    transaction (``backfill_worktree_identities_in``, not the auto-
    transaction wrapper) -- a LATER refusal inside that SAME transaction
    rolls the conversion back too, never leaving a durable half-applied
    identity behind."""

    seed_issue(database, "INFRA-9040", state="queued")
    lane = tmp_path / "rollback-lane"
    lane.mkdir()
    seed_lease(database, issue_id="INFRA-9040", path=lane, worktree_identity=None)
    node_id = "roadmap:legacy-conv"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, parked_reason, created_at, updated_at) "
            "VALUES (?, 1, ?, 'roadmap', ?, ?, NULL, 1, 0, 'planned', NULL, ?, "
            "NULL, ?, ?)",
            (
                node_id,
                PROJECT,
                "INFRA-9040",
                node_id,
                # INFRA-371 correction 34c0d70b (packet 4): an unconverted
                # raw ``worktree:<path>`` claim of the node's OWN resolves
                # to ``wt:legacy:<node_id>`` and now refuses a FIRST bind
                # typed exactly as it already refused a renewal; the
                # composed backfill this test proves rolls back runs
                # regardless of the declared claims.
                json.dumps(["file:src/rollback.py"]),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )

    with (
        pytest.raises(ValueError, match="later refusal"),
        database.transaction() as connection,
    ):
        bind_node_in(
            connection,
            node_id=node_id,
            execution_node="issue:INFRA-9040",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        # A later operation in the SAME outer transaction fails, so
        # the whole thing -- including the backfill's own write --
        # rolls back together with it.
        raise ValueError("later refusal in the same transaction")

    assert (
        database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
            ("INFRA-9040",),
        ).fetchone()["worktree_identity"]
        is None
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM work_node_bindings WHERE node_id = ?", (node_id,)
        ).fetchone()[0]
        == 0
    )


def test_backfill_worktree_identities_in_bounds_hot_path_work_to_one_batch(
    database, tmp_path
):
    """Correction 18656c91 P3: a write boundary composing backfill
    inline (the default ``limit``) converts at most ONE bounded batch
    (:data:`_HOT_PATH_BACKFILL_BATCH`), never a whole large backlog in
    one caller transaction -- the dispatch hot path never pays for an
    arbitrarily large historical backlog."""

    total = _HOT_PATH_BACKFILL_BATCH + 5
    for i in range(total):
        issue_id = f"INFRA-91{i:03d}"
        seed_issue(database, issue_id, state="in_development")
        lane = tmp_path / f"batch-lane-{i}"
        lane.mkdir()
        seed_lease(database, issue_id=issue_id, path=lane, worktree_identity=None)

    with database.transaction() as connection:
        written = backfill_worktree_identities_in(connection, PROJECT)
    assert written == _HOT_PATH_BACKFILL_BATCH
    remaining = database.execute(
        "SELECT COUNT(*) FROM worktree_leases WHERE worktree_identity IS NULL"
    ).fetchone()[0]
    assert remaining == 5


def test_bind_node_composed_backfill_touches_at_most_five_rows(database, tmp_path):
    """Finding 2 (pre-submission critique, correction 18656c91): the
    composed backfill inside ``bind_node_in`` runs its git computation
    INSIDE the caller's own write lock, so it is bounded far tighter
    than the standalone repair's own batch -- at most
    ``_COMPOSED_BACKFILL_LIMIT`` (5) rows, never
    :data:`_HOT_PATH_BACKFILL_BATCH` (25) -- proven through
    :func:`bind_node`, the production path (``cli.py``'s
    ``work-graph bind``)."""

    total = 8
    for i in range(total):
        issue_id = f"INFRA-939{i}"
        seed_issue(database, issue_id, state="in_development")
        lane = tmp_path / f"composed-lane-{i}"
        lane.mkdir()
        seed_lease(database, issue_id=issue_id, path=lane, worktree_identity=None)

    seed_issue(database, "INFRA-9399", state="in_development")
    now_iso = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, parked_reason, created_at, updated_at) "
            "VALUES ('roadmap:composed-bound', 1, ?, 'roadmap', 'INFRA-9399', "
            "'Composed Bound', NULL, 1, 0, 'planned', NULL, '[]', NULL, ?, ?)",
            (PROJECT, now_iso, now_iso),
        )

    bind_node(
        database,
        node_id="roadmap:composed-bound",
        execution_node="issue:INFRA-9399",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )

    remaining = database.execute(
        "SELECT COUNT(*) FROM worktree_leases "
        "WHERE project_key = ? AND worktree_identity IS NULL",
        (PROJECT,),
    ).fetchone()[0]
    assert remaining == total - 5


def test_repair_worktree_identities_holds_no_write_lock_during_git_computation(
    database, tmp_path, monkeypatch
):
    """Finding 2 (pre-submission critique, correction 18656c91): every
    identity for a standalone repair batch is computed BEFORE any write
    lock is taken -- a stub that blocks inside identity computation
    proves a concurrent writer is never blocked while it runs."""

    lane = tmp_path / "slow-lane"
    lane.mkdir()
    seed_issue(database, "INFRA-9500", state="in_development")
    seed_lease(database, issue_id="INFRA-9500", path=lane, worktree_identity=None)

    concurrent_write_succeeded = threading.Event()

    original_resolve = graph_lifecycle.resolve_legacy_row_checkout_in

    def slow_identity(connection, project_key: str, path: str, row_id: str, **kwargs):
        # While THIS call is in flight, a fresh connection to the SAME
        # database file must be able to take its own write lock right
        # away -- proof that repair_worktree_identities holds none
        # during identity computation. (Correction 34c0d70b: repair's
        # lock-free computation is ``resolve_legacy_row_checkout_in``,
        # the one-resolution seam, so that is what is wrapped here.)
        probe = sqlite3.connect(database.path, timeout=2.0)
        try:
            probe.execute("BEGIN IMMEDIATE")
            probe.execute("CREATE TABLE IF NOT EXISTS _lock_probe(x INTEGER)")
            probe.execute("COMMIT")
            concurrent_write_succeeded.set()
        finally:
            probe.close()
        return original_resolve(connection, project_key, path, row_id, **kwargs)

    monkeypatch.setattr(
        graph_lifecycle, "resolve_legacy_row_checkout_in", slow_identity
    )
    result = repair_worktree_identities(database, project_key=PROJECT)
    assert concurrent_write_succeeded.is_set()
    assert result["leases_converted"] == 1


def test_repair_worktree_identities_resumes_after_a_crash_between_batches(
    database, tmp_path
):
    """Correction 18656c91 P3: :func:`repair_worktree_identities` is the
    explicit, standalone maintenance operation -- fixed-size batches with
    durable, crash-safe progress. Progress needs no separate ledger: each
    row's OWN ``worktree_identity IS NULL`` predicate is the resumption
    marker, so a ``batch_size=1`` call converts exactly one row, and a
    SECOND call -- standing in for the process crashing and restarting
    between batches -- picks up exactly the other one, never re-scanning
    or re-processing the first."""

    seed_issue(database, "INFRA-9050", state="in_development")
    seed_issue(database, "INFRA-9051", state="in_development")
    lane_a = tmp_path / "resume-lane-a"
    lane_a.mkdir()
    lane_b = tmp_path / "resume-lane-b"
    lane_b.mkdir()
    seed_lease(database, issue_id="INFRA-9050", path=lane_a, worktree_identity=None)
    seed_lease(database, issue_id="INFRA-9051", path=lane_b, worktree_identity=None)

    result_one = repair_worktree_identities(
        database, batch_size=1, project_key=PROJECT
    )
    assert result_one["leases_converted"] == 1
    assert result_one["remaining"] == 1
    after_one = {
        str(row["lease_id"]): row["worktree_identity"]
        for row in database.execute(
            "SELECT lease_id, worktree_identity FROM worktree_leases"
        ).fetchall()
    }
    converted_first = {k for k, v in after_one.items() if v is not None}
    assert len(converted_first) == 1

    result_two = repair_worktree_identities(
        database, batch_size=1, project_key=PROJECT
    )
    assert result_two["leases_converted"] == 1
    assert result_two["remaining"] == 0
    after_two = {
        str(row["lease_id"]): row["worktree_identity"]
        for row in database.execute(
            "SELECT lease_id, worktree_identity FROM worktree_leases"
        ).fetchall()
    }
    assert all(value is not None for value in after_two.values())
    # The row the first call already converted is untouched by the
    # second -- never re-derived or re-written.
    first_key = next(iter(converted_first))
    assert after_two[first_key] == after_one[first_key]


def test_repair_worktree_identities_service_entry_converts_packets_too(
    database, tmp_path
):
    """The explicit maintenance operation's real service entry point,
    with a real :class:`~hermes_orchestrator.db.Database`: it drains
    BOTH ``worktree_leases`` and ``subagent_packets`` for a project,
    reports an accurate ``remaining`` count, and a replay once the
    backlog is drained converts and reports nothing further."""

    lane = tmp_path / "service-entry-lane"
    lane.mkdir()
    seed_issue(database, "INFRA-9070", state="in_development")
    seed_packet(
        database,
        "service-entry-packet",
        issue_id="INFRA-9070",
        state="reserved",
        worktree=str(lane),
        worktree_identity=None,
    )

    result = repair_worktree_identities(database, batch_size=25)
    assert result["packets_converted"] == 1
    assert result["remaining"] == 0
    row = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        ("service-entry-packet",),
    ).fetchone()
    assert row["worktree_identity"].startswith("wt:phys:")
    assert row["checkout_key"] == os.path.realpath(str(lane))

    replay = repair_worktree_identities(database, batch_size=25)
    assert replay == {
        "leases_converted": 0,
        "packets_converted": 0,
        "nodes_converted": 0,
        "bindings_converted": 0,
        "remaining": 0,
    }


def test_repair_worktree_identities_partial_progress_preserves_the_live_lease(
    database, tmp_path
):
    """Correction 3f756037 (Sol packet 1, critical), the required
    ``work-graph repair-worktree-identities`` partial-progress
    reproduction: a LIVE lease already durably names identity I1 for a
    checkout, and a SAME-PATH ``subagent_packets`` row predates
    migration 0123 (``worktree_identity IS NULL``); the checkout's own
    identity marker was removed per the documented historical-marker
    recovery, exactly as in
    ``test_durable_reconciliation_seeds_a_fresh_packet_from_a_live_lease``.
    The standalone repair operation (through
    :func:`worktree_identity_or_legacy`, correction 3f756037) must
    preserve I1 for the NULL packet row rather than minting a fresh,
    THIRD identity -- exactly the split-identity gap Sol's packet 1
    closes for this path too."""

    shared = tmp_path / "partial-progress-checkout"
    shared.mkdir()

    seed_issue(database, "INFRA-9740", state="in_development")
    i1 = compute_worktree_identity(str(shared))
    seed_lease(database, issue_id="INFRA-9740", path=shared, worktree_identity=i1)

    # The documented recovery: the checkout's own marker is removed --
    # the lease is STILL LIVE, still naming I1.
    (shared / ".hermes-worktree-identity").unlink()
    assert not (shared / ".hermes-worktree-identity").exists()

    seed_issue(database, "INFRA-9741", state="in_development")
    seed_packet(
        database,
        "pkt-partial-progress-1",
        issue_id="INFRA-9741",
        state="planned",
        worktree=str(shared),
        worktree_identity=None,
    )

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["packets_converted"] == 1
    assert result["remaining"] == 0

    packet_identity = database.execute(
        "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
        ("pkt-partial-progress-1",),
    ).fetchone()["worktree_identity"]
    lease_identity = database.execute(
        "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
        ("INFRA-9740",),
    ).fetchone()["worktree_identity"]
    assert lease_identity == i1
    # I1 is preserved -- the packet reconciles onto it, never a fresh,
    # ungrounded THIRD identity.
    assert packet_identity == i1
    reseed = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
        ("pkt-partial-progress-1",),
    ).fetchone()
    assert json.loads(reseed["payload_json"])["source_rows"]


def _seed_legacy_claim_node(
    database,
    *,
    node_id: str,
    issue_id: str,
    raw_path: str,
    with_binding: bool = True,
    project_key: str = PROJECT,
):
    """A pre-0123 ``work_nodes`` row (and, optionally, its
    ``work_node_bindings`` row) holding a RAW ``worktree:<raw_path>``
    claim -- bypassing the normal ``upsert_node_in``/``bind_node_in``
    write paths, which already resolve claims at write time, exactly to
    reproduce what a row written before correction 18656c91 durably
    holds."""

    now_iso = NOW.isoformat()
    raw_claims = [f"worktree:{raw_path}"]
    claims_json = json.dumps(raw_claims, separators=(",", ":"))
    pending = claims_worktree_pending(raw_claims)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, claims_worktree_pending, parked_reason, "
            "created_at, updated_at) "
            "VALUES (?, 1, ?, 'roadmap', ?, ?, NULL, 1, 0, 'planned', NULL, ?, "
            "?, NULL, ?, ?)",
            (
                node_id,
                project_key,
                issue_id,
                node_id,
                claims_json,
                pending,
                now_iso,
                now_iso,
            ),
        )
        if with_binding:
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, claims_json, "
                "claims_worktree_pending, project_key) "
                "VALUES (?, ?, ?, 1, ?, 'placeholder', ?, ?, ?)",
                (
                    node_id,
                    f"issue:{issue_id}",
                    json.dumps({"kind": "manual"}, separators=(",", ":")),
                    now_iso,
                    claims_json,
                    pending,
                    project_key,
                ),
            )


def test_repair_worktree_identities_converts_a_unique_legacy_claim(database, tmp_path):
    """Finding 3 (pre-submission critique, correction 18656c91): a raw,
    non-issue-shaped ``worktree:<path>`` entry in a live roadmap node's
    (and its binding's) ``claims_json`` -- the pre-0123 storage form --
    is converted ONCE, durably, to the typed identity of the UNIQUE
    lease ever recorded at that exact path text; the binding's revision
    bumps the same way :func:`transfer_resources_in` bumps it for any
    other durable claims rewrite. A replay converts nothing further."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "legacy-claim-lane", "feature/legacy")
    lane_path_text = str(lane)
    identity = compute_git_worktree_identity(lane_path_text)

    seed_issue(database, "INFRA-1401", state="in_development")
    seed_lease(database, issue_id="INFRA-1401", path=lane, worktree_identity=identity)
    seed_issue(database, "INFRA-1402", state="in_development")
    _seed_legacy_claim_node(
        database,
        node_id="roadmap:legacy-unique",
        issue_id="INFRA-1402",
        raw_path=lane_path_text,
    )

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["nodes_converted"] == 1
    assert result["bindings_converted"] == 1

    node_claims = json.loads(
        database.execute(
            "SELECT claims_json FROM work_nodes WHERE node_id = ?",
            ("roadmap:legacy-unique",),
        ).fetchone()["claims_json"]
    )
    assert node_claims == [identity]
    binding_row = database.execute(
        "SELECT claims_json, revision FROM work_node_bindings WHERE node_id = ?",
        ("roadmap:legacy-unique",),
    ).fetchone()
    assert json.loads(binding_row["claims_json"]) == [identity]
    assert binding_row["revision"] == 2

    replay = repair_worktree_identities(database, project_key=PROJECT)
    assert replay["nodes_converted"] == 0
    assert replay["bindings_converted"] == 0


def test_repair_worktree_identities_leaves_a_reused_path_legacy_claim_unprovable(
    database, tmp_path
):
    """Finding 3's own required test: a lease at ``path`` is reclaimed,
    the checkout is destroyed and rebuilt (a genuinely different
    physical checkout), and a DIFFERENT issue then registers a new,
    live lease at the IDENTICAL path text. A node's legacy claim naming
    that same raw path can never be safely bound to either -- reused
    path text is ambiguous evidence, never proof -- so repair converts
    it to ``wt:legacy:<node_id>`` instead of the new checkout's identity,
    and a replay writes nothing further."""

    lane = tmp_path / "reused-lane"
    lane.mkdir()
    lane_path_text = str(lane)
    old_identity = compute_worktree_identity(lane_path_text)

    seed_issue(database, "INFRA-1410", state="in_development")
    seed_lease(
        database,
        issue_id="INFRA-1410",
        path=lane,
        worktree_identity=old_identity,
        state="reclaimed",
    )

    shutil.rmtree(lane)
    lane.mkdir()
    new_identity = compute_worktree_identity(lane_path_text)
    assert new_identity != old_identity
    seed_issue(database, "INFRA-1411", state="in_development")
    seed_lease(
        database, issue_id="INFRA-1411", path=lane, worktree_identity=new_identity
    )

    seed_issue(database, "INFRA-1412", state="in_development")
    _seed_legacy_claim_node(
        database,
        node_id="roadmap:legacy-reused",
        issue_id="INFRA-1412",
        raw_path=lane_path_text,
        with_binding=False,
    )

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["nodes_converted"] == 1
    node_claims = json.loads(
        database.execute(
            "SELECT claims_json FROM work_nodes WHERE node_id = ?",
            ("roadmap:legacy-reused",),
        ).fetchone()["claims_json"]
    )
    assert node_claims == ["wt:legacy:roadmap:legacy-reused"]
    assert node_claims != [old_identity]
    assert node_claims != [new_identity]

    replay = repair_worktree_identities(database, project_key=PROJECT)
    assert replay["nodes_converted"] == 0


def _explain_query_plan(connection, sql: str, params: tuple = ()) -> str:
    return "\n".join(
        str(row[3])
        for row in connection.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    )


def test_worktree_identity_indexes_are_used_by_every_hot_path_query(database, tmp_path):
    """Finding 1 (pre-submission critique, correction 18656c91): each
    partial/composite index migration 0123 adds is actually reachable by
    the EXACT query text its own hot path runs -- an index range scan
    (a keyed ``SEARCH`` when the query also filters by project, an
    ordered ``SCAN ... USING INDEX`` when it does not), never a full,
    unindexed ``SCAN TABLE``."""

    other_project = "other-project"
    for project in (PROJECT, other_project):
        for i in range(150):
            issue_id = f"{project}-ENG-{i}"
            seed_issue(database, issue_id, state="in_development", project_key=project)
            lane = tmp_path / f"{project}-lane-{i}"
            lane.mkdir()
            seed_lease(
                database,
                issue_id=issue_id,
                path=lane,
                project_key=project,
                worktree_identity=None if i % 2 == 0 else AUTO_IDENTITY,
                state="reclaimed" if i % 7 == 0 else "leased",
            )
            seed_packet(
                database,
                f"{project}-packet-{i}",
                issue_id=issue_id,
                state="reserved" if i % 3 else "accepted",
                worktree=str(lane),
                worktree_identity=None if i % 2 == 0 else "wt:phys:seed",
                project_key=project,
            )
    database.execute("ANALYZE")
    connection = database._connection

    # 1. The hot-path backfill select (project-scoped) -- both tables.
    plan = _explain_query_plan(
        connection,
        "SELECT lease_id, path FROM worktree_leases "
        "WHERE project_key = ? AND worktree_identity IS NULL "
        "AND state != 'reclaimed' LIMIT ?",
        (PROJECT, 5),
    )
    assert "SEARCH" in plan
    assert "worktree_leases_identity_pending_project_idx" in plan

    plan = _explain_query_plan(
        connection,
        "SELECT packet_id, worktree FROM subagent_packets "
        "WHERE project_key = ? AND worktree_identity IS NULL "
        "AND state IN (?, ?, ?) LIMIT ?",
        (PROJECT, *NON_TERMINAL_PACKET_STATES, 5),
    )
    assert "SEARCH" in plan
    # Either the partial (project_key, packet_id) index or the plain
    # (project_key, state) index the planner may prefer instead both key
    # off ``project_key`` -- either way this is a keyed SEARCH, never a
    # full ``SCAN TABLE``.
    assert (
        "subagent_packets_identity_pending_project_idx" in plan
        or "subagent_packets_project_state_idx" in plan
    )

    # 2. The repair batch -- with ``--project``, and without it.
    plan = _explain_query_plan(
        connection,
        "SELECT lease_id, path FROM worktree_leases "
        "WHERE worktree_identity IS NULL AND state != 'reclaimed' "
        "AND project_key = ? ORDER BY lease_id LIMIT ?",
        (PROJECT, 25),
    )
    assert "SEARCH" in plan
    assert "worktree_leases_identity_pending_project_idx" in plan

    plan = _explain_query_plan(
        connection,
        "SELECT lease_id, path FROM worktree_leases "
        "WHERE worktree_identity IS NULL AND state != 'reclaimed' "
        "ORDER BY lease_id LIMIT ?",
        (25,),
    )
    assert "worktree_leases_identity_pending_idx" in plan
    assert "USING INDEX" in plan
    assert "SCAN TABLE worktree_leases" not in plan

    # 3. The remaining count -- with ``--project``, and without it.
    plan = _explain_query_plan(
        connection,
        "SELECT COUNT(*) FROM worktree_leases "
        "WHERE worktree_identity IS NULL AND state != 'reclaimed' "
        "AND project_key = ?",
        (PROJECT,),
    )
    assert "worktree_leases_identity_pending_project_idx" in plan

    plan = _explain_query_plan(
        connection,
        "SELECT COUNT(*) FROM worktree_leases "
        "WHERE worktree_identity IS NULL AND state != 'reclaimed'",
    )
    assert "USING INDEX" in plan
    assert "SCAN TABLE worktree_leases" not in plan
    assert (
        "worktree_leases_identity_pending_idx" in plan
        or "worktree_leases_identity_pending_project_idx" in plan
    )

    # 4. The resolver's own evidence query (packets).
    plan = _explain_query_plan(
        connection,
        "SELECT worktree, worktree_identity FROM subagent_packets "
        "WHERE project_key = ? AND worktree_identity IS NOT NULL "
        "AND state IN (?, ?, ?)",
        (PROJECT, *NON_TERMINAL_PACKET_STATES),
    )
    assert "SEARCH" in plan
    assert "subagent_packets_project_state_idx" in plan


# --- Sol correction 97071647 (P2/P3): relative-path anchoring, never- ------
# retargeting resolution, indexed legacy conversion, bounded repair ---------


def test_worktree_identity_or_legacy_anchors_relative_path_to_repo_root(
    database, tmp_path
):
    """Correction 97071647 (P2): ``worktree_identity_or_legacy`` (the
    backfill compatibility rule for a NULL-identity lease/packet row)
    never hands a RELATIVE stored path straight to ``compute`` -- that
    resolves it against the calling PROCESS's current working
    directory, which is not durable and not anchored to the row at all.
    A relative path is instead anchored ONLY against the project's own
    durable repository root (``project_teams.repo_path``); with no repo
    root recorded, the answer is the row's own ``wt:legacy:<row_id>``,
    never a value that happens to depend on cwd."""

    repo_root = tmp_path / "repo-root"
    (repo_root / "rel-lane").mkdir(parents=True)
    expected = compute_worktree_identity(str(repo_root / "rel-lane"))

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES (?, 1, 'ready', ?, 'main', ?, ?)",
            (PROJECT, str(repo_root), NOW.isoformat(), NOW.isoformat()),
        )

    with database.transaction() as connection:
        anchored = graph_lifecycle.worktree_identity_or_legacy(
            connection, PROJECT, "rel-lane", "row-1"
        )
    assert anchored == expected

    # No repo root recorded for a DIFFERENT project -> the identical
    # relative text is simply unprovable, even though a directory of
    # that exact name may coincidentally exist under the real cwd.
    (Path.cwd() / "rel-lane-coincidence").mkdir(exist_ok=True)
    try:
        with database.transaction() as connection:
            unanchored = graph_lifecycle.worktree_identity_or_legacy(
                connection, "no-repo-root-project", "rel-lane-coincidence", "row-2"
            )
    finally:
        (Path.cwd() / "rel-lane-coincidence").rmdir()
    assert unanchored == "wt:legacy:row-2"


def test_worktree_identity_or_legacy_reconciles_from_a_single_durable_seed(
    database, tmp_path
):
    """Correction 3f756037 (Sol packet 1, critical): ``worktree_identity_
    or_legacy`` -- the standalone repair/backfill compatibility rule --
    is one of the paths that may mint a fresh identity marker, so it
    must consult durable seed evidence exactly like the live write
    boundaries. A checkout with NO marker yet, but exactly ONE distinct
    durable ``wt:phys:`` identity already live for its own path (a
    live lease row, say -- the exact ``repair preserves I1`` shape),
    reconciles the fresh marker onto that identity instead of minting
    an ungrounded new uuid."""

    lane = tmp_path / "lane"
    lane.mkdir()
    seed_a = format_phys_worktree_identity("11111111111111111111111111111111")
    seed_lease(database, issue_id="INFRA-9720", path=lane, worktree_identity=seed_a)
    assert not (lane / ".hermes-worktree-identity").exists()

    with database.transaction() as connection:
        identity = graph_lifecycle.worktree_identity_or_legacy(
            connection, PROJECT, str(lane), "row-reconcile-1"
        )
    assert identity == seed_a
    assert (lane / ".hermes-worktree-identity").read_text(encoding="utf-8") == (
        parse_worktree_identity(seed_a).value
    )


def test_worktree_identity_or_legacy_refuses_seed_conflict_never_downgrades(
    database, tmp_path
):
    """Correction 3f756037 (Sol packet 1, critical): MORE THAN ONE
    distinct durable identity live for a checkout's own path refuses
    typed through ``worktree_identity_or_legacy`` too -- it is NEVER
    silently downgraded to ``wt:legacy``, which would durably discard
    the conflict instead of surfacing it for an operator to resolve."""

    lane = tmp_path / "lane-conflict"
    lane.mkdir()
    seed_lease(
        database,
        issue_id="INFRA-9721",
        path=lane,
        worktree_identity="wt:phys:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    )
    seed_packet(
        database,
        "pkt-legacy-conflict-1",
        issue_id="INFRA-9722",
        state="planned",
        worktree=str(lane),
        worktree_identity="wt:phys:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    )

    with (
        database.transaction() as connection,
        pytest.raises(graph_lifecycle._DurableWorktreeIdentitySeedConflict),
    ):
        graph_lifecycle.worktree_identity_or_legacy(
            connection, PROJECT, str(lane), "row-conflict-1"
        )
    assert not (lane / ".hermes-worktree-identity").exists()


def test_worktree_identity_or_legacy_refuses_existing_marker_mismatch(
    database, tmp_path
):
    """Correction 3f756037 (Sol packet 1, critical): an EXISTING marker
    that disagrees with the ONE durable identity live for this
    checkout's own path refuses typed through ``worktree_identity_or_
    legacy`` too, rather than silently reading back whatever the
    marker happens to hold -- and never downgrades to ``wt:legacy``."""

    lane = tmp_path / "lane-mismatch"
    lane.mkdir()
    installed = compute_worktree_identity(str(lane))
    seed_a = format_phys_worktree_identity("22222222222222222222222222222222")
    assert installed != seed_a
    seed_lease(database, issue_id="INFRA-9723", path=lane, worktree_identity=seed_a)

    with (
        database.transaction() as connection,
        pytest.raises(graph_lifecycle._DurableWorktreeIdentitySeedMismatch),
    ):
        graph_lifecycle.worktree_identity_or_legacy(
            connection, PROJECT, str(lane), "row-mismatch-1"
        )
    # Zero writes: the pre-existing marker is untouched.
    assert compute_worktree_identity(str(lane)) == installed


def test_composed_backfill_boundary_reconciles_from_durable_seed_and_sets_checkout_key(
    database, tmp_path
):
    """Correction 3f756037 (Sol packets 1 and 2): the composed backfill
    ``bind_node_in``/``transfer_resources_in``/``upsert_node_in`` share
    (:func:`backfill_worktree_identities_in`, bounded by
    ``_COMPOSED_BACKFILL_LIMIT``) is one of the required paths that must
    consult durable seed evidence before minting, and must persist the
    new ``checkout_key`` column alongside ``worktree_identity`` for a
    row it converts."""

    lane = tmp_path / "composed-lane"
    lane.mkdir()
    seed_a = format_phys_worktree_identity("33333333333333333333333333333333")
    seed_lease(database, issue_id="INFRA-9724", path=lane, worktree_identity=seed_a)
    seed_issue(database, "INFRA-9725", state="in_development")
    seed_packet(
        database,
        "pkt-composed-1",
        issue_id="INFRA-9725",
        state="planned",
        worktree=str(lane),
        worktree_identity=None,
    )

    with database.transaction() as connection:
        written = graph_lifecycle.backfill_worktree_identities_in(
            connection, PROJECT, limit=graph_lifecycle._COMPOSED_BACKFILL_LIMIT
        )
    assert written == 1
    row = database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        ("pkt-composed-1",),
    ).fetchone()
    assert row["worktree_identity"] == seed_a
    assert row["checkout_key"] == os.path.realpath(str(lane))
    reseed = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
        ("pkt-composed-1",),
    ).fetchone()
    assert json.loads(reseed["payload_json"])["source_rows"]


def test_composed_bind_backfill_is_atomic_and_replay_writes_nothing(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), case 3 (composed
    backfill half) -- the PRODUCTION composed path ``bind_node_in``
    (shared verbatim by ``transfer_resources_in``/``upsert_node_in``)
    composes ``backfill_worktree_identities_in`` inline, on the
    caller's own transaction: the identity CAS and its
    ``identity_reseeded`` event must commit or roll back TOGETHER with
    the rest of that transaction's writes, never independently. An
    injected failure right after the composed backfill call, still
    inside the SAME transaction, rolls back the identity conversion and
    its event exactly like every other write on that connection; the
    retry that actually commits converts the row and journals exactly
    one event; a further replay (the row is no longer NULL, and the
    binding is now identical) converts zero rows and journals zero
    further events."""

    lane = tmp_path / "composed-atomic-lane"
    lane.mkdir()

    # The roadmap node bind_node_in operates on -- created BEFORE the
    # pending lease/packet below so its own composed backfill (inside
    # upsert_node) cannot consume them first.
    seed_issue(database, "INFRA-9752", state="queued")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:composed-atomic-bind",
        project_key=PROJECT,
        title="Composed Atomic Bind",
        issue_id="INFRA-9752",
    )

    seed_a = format_phys_worktree_identity("44444444444444444444444444444444")
    seed_lease(database, issue_id="INFRA-9750", path=lane, worktree_identity=seed_a)
    seed_issue(database, "INFRA-9751", state="in_development")
    seed_packet(
        database,
        "pkt-composed-atomic-1",
        issue_id="INFRA-9751",
        state="planned",
        worktree=str(lane),
        worktree_identity=None,
    )

    def _packet_identity():
        return database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            ("pkt-composed-atomic-1",),
        ).fetchone()["worktree_identity"]

    def _reseed_event_count() -> int:
        return database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded'"
        ).fetchone()[0]

    def _binding_row_count() -> int:
        return database.execute(
            "SELECT COUNT(*) FROM work_node_bindings WHERE node_id = ?",
            ("roadmap:composed-atomic-bind",),
        ).fetchone()[0]

    assert _packet_identity() is None
    assert _reseed_event_count() == 0
    assert _binding_row_count() == 0

    # -- Rollback-together: an injected failure AFTER the composed
    # backfill, still inside the SAME transaction as bind_node_in's own
    # write, must undo BOTH together.
    with (
        pytest.raises(RuntimeError, match="injected failure"),
        database.transaction() as connection,
    ):
        bind_node_in(
            connection,
            node_id="roadmap:composed-atomic-bind",
            execution_node="issue:INFRA-9752",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
        raise RuntimeError("injected failure after composed backfill")

    assert _packet_identity() is None
    assert _reseed_event_count() == 0
    assert _binding_row_count() == 0

    # -- Commit-together: the retry, with no injected failure, commits
    # the identity CAS and its event alongside the binding write.
    with database.transaction() as connection:
        bind_node_in(
            connection,
            node_id="roadmap:composed-atomic-bind",
            execution_node="issue:INFRA-9752",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

    assert _packet_identity() == seed_a
    assert _reseed_event_count() == 1
    assert _binding_row_count() == 1
    reseed = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
        ("pkt-composed-atomic-1",),
    ).fetchone()
    assert json.loads(reseed["payload_json"])["source_rows"] == [
        "worktree_leases:lease-INFRA-9750"
    ]

    # -- Replay: the packet's identity is no longer NULL, and the
    # binding is now byte-identical, so a further composed backfill
    # through the identical entry point converts zero rows and
    # journals zero further events -- nothing new anywhere.
    packets_snapshot = database.execute(
        "SELECT * FROM subagent_packets ORDER BY packet_id"
    ).fetchall()
    events_snapshot = database.execute(
        "SELECT * FROM events ORDER BY event_id"
    ).fetchall()
    bindings_snapshot = database.execute(
        "SELECT * FROM work_node_bindings ORDER BY node_id"
    ).fetchall()

    with database.transaction() as connection:
        bind_node_in(
            connection,
            node_id="roadmap:composed-atomic-bind",
            execution_node="issue:INFRA-9752",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

    assert (
        database.execute(
            "SELECT * FROM subagent_packets ORDER BY packet_id"
        ).fetchall()
        == packets_snapshot
    )
    assert (
        database.execute("SELECT * FROM events ORDER BY event_id").fetchall()
        == events_snapshot
    )
    assert (
        database.execute(
            "SELECT * FROM work_node_bindings ORDER BY node_id"
        ).fetchall()
        == bindings_snapshot
    )


def test_composed_bind_backfill_competing_attempts_emit_one_reconciliation_event(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 45505909 (packet 1, critical), case 3 (composed
    backfill half): two INDEPENDENT composed-backfill call sites in the
    same project -- two separate ``bind_node_in`` bindings, each
    composing ``backfill_worktree_identities_in`` on its own
    transaction -- both sweep the SAME NULL-identity packet row. The
    write-time CAS (``UPDATE ... WHERE worktree_identity IS NULL``) and
    the SELECT's identical predicate let only the transaction that
    actually commits first convert it; the second's own SELECT no
    longer even matches the row (already non-NULL) and so it appends no
    further event -- one identity, one event, never a duplicate, exactly
    the guarantee a genuine concurrent race relies on."""

    lane = tmp_path / "composed-competing-lane"
    lane.mkdir()

    seed_issue(database, "INFRA-9760", state="queued")
    seed_issue(database, "INFRA-9761", state="queued")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:composed-competing-a",
        project_key=PROJECT,
        title="Composed Competing A",
        issue_id="INFRA-9760",
    )
    store.upsert_node(
        node_id="roadmap:composed-competing-b",
        project_key=PROJECT,
        title="Composed Competing B",
        issue_id="INFRA-9761",
    )

    seed_a = format_phys_worktree_identity("55555555555555555555555555555555")
    seed_lease(database, issue_id="INFRA-9762", path=lane, worktree_identity=seed_a)
    seed_issue(database, "INFRA-9763", state="in_development")
    seed_packet(
        database,
        "pkt-composed-competing-1",
        issue_id="INFRA-9763",
        state="planned",
        worktree=str(lane),
        worktree_identity=None,
    )

    with database.transaction() as connection:
        bind_node_in(
            connection,
            node_id="roadmap:composed-competing-a",
            execution_node="issue:INFRA-9760",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )
    with database.transaction() as connection:
        bind_node_in(
            connection,
            node_id="roadmap:composed-competing-b",
            execution_node="issue:INFRA-9761",
            completion={"kind": "manual"},
            expected_revision=0,
            now=NOW,
        )

    row = database.execute(
        "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
        ("pkt-composed-competing-1",),
    ).fetchone()
    assert row["worktree_identity"] == seed_a
    events = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
        ("pkt-composed-competing-1",),
    ).fetchall()
    assert len(events) == 1
    assert json.loads(events[0]["payload_json"])["source_rows"] == [
        "worktree_leases:lease-INFRA-9762"
    ]


def test_backfill_relative_lease_and_packet_paths_converge_regardless_of_cwd(
    database, tmp_path, monkeypatch
):
    """Correction 97071647 (P2) required test: a ``worktree_leases`` row
    and a ``subagent_packets`` row, BOTH storing the identical RELATIVE
    path text, backfill to the SAME deterministic identity from two
    different cwd values and after a genuine close/open restart --
    anchored on the project's durable repository root, never on
    whichever directory the backfill happens to run from."""

    repo_root = tmp_path / "repo-root"
    lane = repo_root / "rel-shared-lane"
    lane.mkdir(parents=True)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, created_at, updated_at) "
            "VALUES (?, 1, 'ready', ?, 'main', ?, ?)",
            (PROJECT, str(repo_root), NOW.isoformat(), NOW.isoformat()),
        )
    seed_issue(database, "INFRA-9700", state="in_development")
    seed_issue(database, "INFRA-9701", state="in_development")
    seed_lease(
        database,
        issue_id="INFRA-9700",
        path="rel-shared-lane",
        worktree_identity=None,
    )
    seed_packet(
        database,
        "rel-shared-packet",
        issue_id="INFRA-9701",
        state="reserved",
        worktree="rel-shared-lane",
        worktree_identity=None,
    )
    expected = compute_worktree_identity(str(lane))

    cwd_a = tmp_path / "cwd-a"
    cwd_a.mkdir()
    monkeypatch.chdir(cwd_a)
    backfill_worktree_identities(database, PROJECT)
    lease_identity = database.execute(
        "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
        ("INFRA-9700",),
    ).fetchone()["worktree_identity"]
    packet_identity = database.execute(
        "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
        ("rel-shared-packet",),
    ).fetchone()["worktree_identity"]
    assert lease_identity == expected
    assert packet_identity == expected

    # A genuine close/open restart from a THIRD, unrelated cwd answers
    # identically -- the already-backfilled rows are untouched (CAS on
    # IS NULL), and a fresh backfill call is a no-op.
    cwd_b = tmp_path / "cwd-b"
    cwd_b.mkdir()
    monkeypatch.chdir(cwd_b)
    db_path = database.path
    database.close()
    reopened = Database.open(db_path)
    try:
        assert backfill_worktree_identities(reopened, PROJECT) == 0
        assert (
            reopened.execute(
                "SELECT worktree_identity FROM worktree_leases WHERE issue_id = ?",
                ("INFRA-9700",),
            ).fetchone()["worktree_identity"]
            == expected
        )
        assert (
            reopened.execute(
                "SELECT worktree_identity FROM subagent_packets "
                "WHERE packet_id = ?",
                ("rel-shared-packet",),
            ).fetchone()["worktree_identity"]
            == expected
        )
    finally:
        reopened.close()


def test_legacy_claim_conversion_and_third_batch_indexes_are_used(
    database, tmp_path
):
    """Correction 97071647 (P3): the legacy claims_json conversion's own
    historical-uniqueness lookup (``_historical_identities_for_path``)
    and the standalone repair's third batch (node/binding conversion,
    plus its own remaining count) all reach an index -- never a full
    table scan -- however many unrelated live/terminal rows the project
    also holds."""

    other_project = "other-project-legacy"
    for project in (PROJECT, other_project):
        for i in range(120):
            issue_id = f"{project}-LEG-{i}"
            seed_issue(database, issue_id, state="in_development", project_key=project)
            lane = tmp_path / f"{project}-leg-lane-{i}"
            lane.mkdir()
            seed_lease(
                database,
                issue_id=issue_id,
                path=lane,
                project_key=project,
                state="reclaimed" if i % 5 == 0 else "leased",
            )
            node_id = f"roadmap:leg-node-{project}-{i}"
            _seed_legacy_claim_node(
                database,
                node_id=node_id,
                issue_id=issue_id,
                raw_path=str(lane),
                project_key=project,
                with_binding=True,
            )
        # Correction 1b5bd510 (P2): a realistic table is overwhelmingly
        # NOT pending -- most rows are already converted or never held a
        # ``worktree:`` claim at all. A pathological all-rows-pending
        # table (the shape this test seeded before) makes the planner's
        # own cost estimate indifferent between the partial index and a
        # table scan, which proves nothing about the real hot path; a
        # realistic majority of non-pending rows is what the index must
        # actually beat.
        now_iso = NOW.isoformat()
        with database.transaction() as connection:
            for i in range(600):
                node_id = f"roadmap:leg-converted-{project}-{i}"
                connection.execute(
                    "INSERT INTO work_nodes(node_id, schema_version, "
                    "project_key, kind, issue_id, title, deliverable, "
                    "authorized, optional, state, owner_role, claims_json, "
                    "parked_reason, created_at, updated_at) "
                    "VALUES (?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, "
                    "'done', NULL, '[]', NULL, ?, ?)",
                    (node_id, project, node_id, now_iso, now_iso),
                )
                connection.execute(
                    "INSERT INTO work_node_bindings(node_id, execution_node, "
                    "completion_json, revision, updated_at, scope_hash, "
                    "claims_json) VALUES (?, ?, ?, 1, ?, 'placeholder', '[]')",
                    (
                        node_id,
                        f"issue:{node_id}",
                        json.dumps({"kind": "manual"}, separators=(",", ":")),
                        now_iso,
                    ),
                )
    database.execute("ANALYZE")
    connection = database._connection

    # 1. The historical-uniqueness lookup, both tables.
    plan = _explain_query_plan(
        connection,
        "SELECT worktree_identity FROM worktree_leases "
        "WHERE project_key = ? AND path = ? AND worktree_identity IS NOT NULL",
        (PROJECT, str(tmp_path / f"{PROJECT}-leg-lane-0")),
    )
    assert "SEARCH" in plan
    assert "worktree_leases_project_path_idx" in plan

    plan = _explain_query_plan(
        connection,
        "SELECT worktree_identity FROM subagent_packets "
        "WHERE project_key = ? AND worktree = ? AND worktree_identity IS NOT NULL",
        (PROJECT, str(tmp_path / f"{PROJECT}-leg-lane-0")),
    )
    assert "SEARCH" in plan
    assert "subagent_packets_project_worktree_idx" in plan

    # 2. The repair third batch's own select and remaining count, on
    # ``work_nodes`` -- global and project-scoped each reach their own
    # dedicated partial index (correction 4bb79c5b P2 adds the
    # project-keyed one; the global one predates it).
    plan = _explain_query_plan(
        connection,
        "SELECT node_id, project_key, claims_json FROM work_nodes "
        "WHERE claims_worktree_pending = 1 ORDER BY node_id LIMIT 5",
    )
    assert "work_nodes_worktree_pending_idx" in plan
    assert "SCAN TABLE work_nodes" not in plan
    assert "USE TEMP B-TREE" not in plan

    # ``INDEXED BY`` matches the real query text ``repair_worktree_
    # identities`` runs (correction 4bb79c5b P2): the project index is
    # pinned explicitly there, never left to the planner's own cost
    # estimate -- which, absent a fresh ``ANALYZE``, can otherwise favor
    # the global index and walk every OTHER project's pending rows as a
    # residual filter instead.
    plan = _explain_query_plan(
        connection,
        "SELECT node_id, project_key, claims_json FROM work_nodes "
        "INDEXED BY work_nodes_worktree_pending_project_idx "
        "WHERE claims_worktree_pending = 1 AND project_key = ? "
        "ORDER BY node_id LIMIT 5",
        (PROJECT,),
    )
    assert "work_nodes_worktree_pending_project_idx" in plan
    assert "SCAN TABLE work_nodes" not in plan
    assert "USE TEMP B-TREE" not in plan

    plan = _explain_query_plan(
        connection,
        "SELECT COUNT(*) FROM work_nodes WHERE claims_worktree_pending = 1",
    )
    assert "work_nodes_worktree_pending_idx" in plan

    plan = _explain_query_plan(
        connection,
        "SELECT COUNT(*) FROM work_nodes "
        "INDEXED BY work_nodes_worktree_pending_project_idx "
        "WHERE claims_worktree_pending = 1 AND project_key = ?",
        (PROJECT,),
    )
    assert "work_nodes_worktree_pending_project_idx" in plan

    # 3. The repair third batch on ``work_node_bindings``: the global
    # (no ``--project``) select/count is a direct index range scan over
    # ITS OWN global partial index. The project-scoped case (correction
    # 3f756037 P3) is now driven DIRECTLY off ``work_node_bindings``'
    # own project-keyed partial index -- no join onto ``work_nodes`` at
    # all, and no dependency on the target project's total node count,
    # only its own pending binding count.
    plan = _explain_query_plan(
        connection,
        "SELECT b.node_id AS node_id, n.project_key AS project_key, "
        "b.claims_json AS claims_json FROM work_node_bindings b "
        "JOIN work_nodes n USING(node_id) "
        "WHERE b.claims_worktree_pending = 1 ORDER BY b.node_id LIMIT 5",
    )
    assert "work_node_bindings_worktree_pending_idx" in plan
    assert "SCAN TABLE work_node_bindings" not in plan
    assert "USE TEMP B-TREE" not in plan

    plan = _explain_query_plan(
        connection,
        "SELECT COUNT(*) FROM work_node_bindings WHERE claims_worktree_pending = 1",
    )
    assert "work_node_bindings_worktree_pending_idx" in plan

    # ``INDEXED BY`` matches the real query text ``repair_worktree_
    # identities`` runs (correction 3f756037 P3): the project-keyed
    # partial index is pinned explicitly, never left to the planner's
    # own cost estimate.
    project_scoped_binding_sql = (
        "SELECT node_id, project_key FROM work_node_bindings "
        "INDEXED BY work_node_bindings_worktree_pending_project_idx "
        "WHERE project_key = ? AND claims_worktree_pending = 1 "
        "ORDER BY node_id LIMIT 5"
    )
    plan_rows = connection.execute(
        f"EXPLAIN QUERY PLAN {project_scoped_binding_sql}", (PROJECT,)
    ).fetchall()
    plan = "\n".join(str(row[3]) for row in plan_rows)
    assert "work_node_bindings_worktree_pending_project_idx" in str(plan_rows[0][3])
    assert str(plan_rows[0][3]).startswith("SEARCH work_node_bindings ")
    assert "SCAN TABLE" not in plan

    plan_rows = connection.execute(
        "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM work_node_bindings "
        "INDEXED BY work_node_bindings_worktree_pending_project_idx "
        "WHERE project_key = ? AND claims_worktree_pending = 1",
        (PROJECT,),
    ).fetchall()
    plan = "\n".join(str(row[3]) for row in plan_rows)
    assert "work_node_bindings_worktree_pending_project_idx" in str(plan_rows[0][3])
    assert str(plan_rows[0][3]).startswith("SEARCH work_node_bindings ")
    assert "SCAN TABLE" not in plan


def test_repair_third_batch_inspects_bounded_rows_despite_large_backlog(
    tmp_path,
):
    """Correction 97071647 (P3) required test: with FAR more unrelated
    live nodes and terminal lease/packet history than ``batch_size``,
    one ``repair_worktree_identities`` call's SQL statement count for a
    small backlog is IDENTICAL to its statement count for a large one --
    the batch select is an indexed range scan bounded by ``batch_size``,
    never a scan proportional to the backlog."""

    def run_repair_and_count_statements(db_path, unrelated_count):
        db = Database.open(db_path)
        try:
            for i in range(unrelated_count):
                issue_id = f"BOUND-{i}"
                seed_issue(db, issue_id, state="done", project_key=PROJECT)
                node_id = f"roadmap:bound-unrelated-{i}"
                with db.transaction() as connection:
                    connection.execute(
                        "INSERT INTO work_nodes(node_id, schema_version, "
                        "project_key, kind, issue_id, title, deliverable, "
                        "authorized, optional, state, owner_role, claims_json, "
                        "parked_reason, created_at, updated_at) "
                        "VALUES (?, 1, ?, 'roadmap', ?, ?, NULL, 1, 0, 'done', "
                        "NULL, '[]', NULL, ?, ?)",
                        (
                            node_id,
                            PROJECT,
                            issue_id,
                            node_id,
                            NOW.isoformat(),
                            NOW.isoformat(),
                        ),
                    )
            # Exactly ONE row this repair call can actually convert.
            seed_issue(db, "BOUND-TARGET", state="in_development", project_key=PROJECT)
            lane = tmp_path / f"bound-target-lane-{unrelated_count}"
            lane.mkdir()
            seed_lease(db, issue_id="BOUND-TARGET", path=lane, project_key=PROJECT)
            _seed_legacy_claim_node(
                db,
                node_id="roadmap:bound-target",
                issue_id="BOUND-TARGET",
                raw_path=str(lane),
                with_binding=False,
            )
            statements: list[str] = []
            db._connection.set_trace_callback(statements.append)
            try:
                result = repair_worktree_identities(
                    db, batch_size=1, project_key=PROJECT
                )
            finally:
                db._connection.set_trace_callback(None)
            assert result["nodes_converted"] == 1
            return statements
        finally:
            db.close()

    small = run_repair_and_count_statements(tmp_path / "bounded-small.db", 3)
    large = run_repair_and_count_statements(tmp_path / "bounded-large.db", 400)
    assert len(small) == len(large)


def test_repair_third_batch_race_interrupted_between_batches_no_reclassification(
    tmp_path,
):
    """Correction 97071647 (P3) required test: two connections race the
    repair's third (node/binding) batch, and the call is interrupted
    between batches (standing in for a crash/restart) -- exactly one CAS
    winner per row, deterministic resume, and a row already converted by
    one connection is never reclassified or reprocessed by the other."""

    db_path = tmp_path / "race.db"
    primary = Database.open(db_path)
    try:
        seed_issue(primary, "INFRA-9800", state="in_development")
        lane = tmp_path / "race-third-batch-lane"
        lane.mkdir()
        seed_lease(primary, issue_id="INFRA-9800", path=lane)
        _seed_legacy_claim_node(
            primary,
            node_id="roadmap:race-third-batch",
            issue_id="INFRA-9800",
            raw_path=str(lane),
            with_binding=True,
        )
        expected = text_worktree_identity(str(lane))
    finally:
        primary.close()

    connection_a = Database.open(db_path)
    connection_b = Database.open(db_path)
    try:
        result_a = repair_worktree_identities(
            connection_a, batch_size=1, project_key=PROJECT
        )
        result_b = repair_worktree_identities(
            connection_b, batch_size=1, project_key=PROJECT
        )
        # Exactly one of the two calls performs the conversion; the
        # other finds nothing left pending -- never both, never neither.
        assert sorted((result_a["nodes_converted"], result_b["nodes_converted"])) == [
            0,
            1,
        ]
        assert sorted(
            (result_a["bindings_converted"], result_b["bindings_converted"])
        ) == [0, 1]

        node_claims = json.loads(
            connection_a.execute(
                "SELECT claims_json FROM work_nodes WHERE node_id = ?",
                ("roadmap:race-third-batch",),
            ).fetchone()["claims_json"]
        )
        binding_claims = json.loads(
            connection_a.execute(
                "SELECT claims_json FROM work_node_bindings WHERE node_id = ?",
                ("roadmap:race-third-batch",),
            ).fetchone()["claims_json"]
        )
        assert node_claims == [expected]
        assert binding_claims == [expected]

        # A THIRD call -- standing in for resuming after an interrupt --
        # finds nothing left to convert and reclassifies nothing.
        result_c = repair_worktree_identities(
            connection_a, batch_size=1, project_key=PROJECT
        )
        assert result_c["nodes_converted"] == 0
        assert result_c["bindings_converted"] == 0
        assert result_c["remaining"] == 0
    finally:
        connection_a.close()
        connection_b.close()


def test_repair_third_batch_never_selects_worktree_substring_inside_other_claims(
    database,
):
    """Correction 1b5bd510 (P2) required test: a claim whose VALUE
    merely CONTAINS the text ``worktree:`` somewhere in its middle --
    e.g. a file claim literally named ``file:src/worktree:adapter.py``
    -- is not a raw legacy marker (``_convert_legacy_claims_json`` only
    ever rewrites an element that STARTS WITH ``worktree:``), so it must
    never be selected, never counted as pending, and never classified as
    convertible; ``remaining`` converges to zero even though such a
    claim is present forever."""

    now_iso = NOW.isoformat()
    file_claim = "file:src/worktree:adapter.py"
    node_id = "roadmap:substring-false-positive"
    seed_issue(database, "INFRA-9500", state="in_development", project_key=PROJECT)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, "
            "kind, issue_id, title, deliverable, authorized, optional, "
            "state, owner_role, claims_json, parked_reason, created_at, "
            "updated_at) VALUES (?, 1, ?, 'roadmap', ?, ?, NULL, 1, 0, "
            "'planned', NULL, ?, NULL, ?, ?)",
            (
                node_id,
                PROJECT,
                "INFRA-9500",
                node_id,
                json.dumps([file_claim], separators=(",", ":")),
                now_iso,
                now_iso,
            ),
        )
        connection.execute(
            "INSERT INTO work_node_bindings(node_id, execution_node, "
            "completion_json, revision, updated_at, scope_hash, "
            "claims_json) VALUES (?, ?, ?, 1, ?, 'placeholder', ?)",
            (
                node_id,
                "issue:INFRA-9500",
                json.dumps({"kind": "manual"}, separators=(",", ":")),
                now_iso,
                json.dumps([file_claim], separators=(",", ":")),
            ),
        )

    # The generated column itself never flags this row.
    pending_node = database.execute(
        "SELECT claims_worktree_pending FROM work_nodes WHERE node_id = ?",
        (node_id,),
    ).fetchone()["claims_worktree_pending"]
    pending_binding = database.execute(
        "SELECT claims_worktree_pending FROM work_node_bindings WHERE node_id = ?",
        (node_id,),
    ).fetchone()["claims_worktree_pending"]
    assert pending_node == 0
    assert pending_binding == 0

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["nodes_converted"] == 0
    assert result["bindings_converted"] == 0
    assert result["remaining"] == 0

    # The claim text is untouched -- never rewritten, never misclassified.
    node_claims = json.loads(
        database.execute(
            "SELECT claims_json FROM work_nodes WHERE node_id = ?", (node_id,)
        ).fetchone()["claims_json"]
    )
    binding_claims = json.loads(
        database.execute(
            "SELECT claims_json FROM work_node_bindings WHERE node_id = ?",
            (node_id,),
        ).fetchone()["claims_json"]
    )
    assert node_claims == [file_claim]
    assert binding_claims == [file_claim]


def test_repair_third_batch_false_positives_never_pending_genuine_claim_converges(
    database, tmp_path
):
    """Correction 4bb79c5b (P3) required test: two more false-positive
    shapes the OLD generated-column ``LIKE '%"worktree:%'`` predicate
    could never see past, because it tested the raw serialized
    ``claims_json`` TEXT instead of each decoded array element -- (1) a
    claim whose VALUE embeds a literal double quote right before the
    text ``worktree:`` (``file:src/"worktree:adapter.py`` serializes as
    ``["file:src/\\"worktree:adapter.py"]``, reproducing the exact
    ``"worktree:`` byte sequence with no element actually starting
    there), and (2) a differently-cased spelling (``WorkTree:/x``) that
    SQLite's ASCII case-insensitive ``LIKE`` matched forever even though
    :func:`_convert_legacy_claims_json`'s ``str.startswith`` is
    case-sensitive and would never touch it. Seeded on BOTH
    ``work_nodes`` and ``work_node_bindings``: the STORED
    ``claims_worktree_pending`` column is 0 for both, repair converts
    zero rows, the claim bytes are untouched, and ``remaining`` is 0 --
    on the SAME connection, after a replay, AND after a close/reopen.

    A genuine raw ``worktree:<path>`` claim seeded alongside proves the
    fix does not also swallow real evidence: it stays selectable,
    converts exactly once, is CAS-safe, and remains convergent."""

    now_iso = NOW.isoformat()
    quote_claim = 'file:src/"worktree:adapter.py'
    case_claim = "WorkTree:/x"
    false_positive_node = "roadmap:false-positive-quote-case"

    def _seed_raw(node_id, issue_id, claims):
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_nodes(node_id, schema_version, project_key, "
                "kind, issue_id, title, deliverable, authorized, optional, "
                "state, owner_role, claims_json, parked_reason, created_at, "
                "updated_at) VALUES (?, 1, ?, 'roadmap', ?, ?, NULL, 1, 0, "
                "'planned', NULL, ?, NULL, ?, ?)",
                (
                    node_id,
                    PROJECT,
                    issue_id,
                    node_id,
                    json.dumps(claims, separators=(",", ":")),
                    now_iso,
                    now_iso,
                ),
            )
            connection.execute(
                "INSERT INTO work_node_bindings(node_id, execution_node, "
                "completion_json, revision, updated_at, scope_hash, "
                "claims_json) VALUES (?, ?, ?, 1, ?, 'placeholder', ?)",
                (
                    node_id,
                    f"issue:{issue_id}",
                    json.dumps({"kind": "manual"}, separators=(",", ":")),
                    now_iso,
                    json.dumps(claims, separators=(",", ":")),
                ),
            )

    seed_issue(database, "INFRA-9501", state="in_development", project_key=PROJECT)
    _seed_raw(false_positive_node, "INFRA-9501", [quote_claim, case_claim])

    # A genuine raw path claim, seeded alongside, to prove the false
    # positives above are excluded WITHOUT also excluding real evidence.
    lane = tmp_path / "false-positive-genuine-lane"
    lane.mkdir()
    seed_issue(database, "INFRA-9502", state="in_development", project_key=PROJECT)
    seed_lease(database, issue_id="INFRA-9502", path=lane, project_key=PROJECT)
    genuine_node = "roadmap:false-positive-genuine"
    _seed_legacy_claim_node(
        database,
        node_id=genuine_node,
        issue_id="INFRA-9502",
        raw_path=str(lane),
        with_binding=True,
    )
    expected_identity = text_worktree_identity(str(lane))

    def _pending(table, node_id):
        return database.execute(
            f"SELECT claims_worktree_pending FROM {table} WHERE node_id = ?",
            (node_id,),
        ).fetchone()["claims_worktree_pending"]

    assert _pending("work_nodes", false_positive_node) == 0
    assert _pending("work_node_bindings", false_positive_node) == 0
    assert _pending("work_nodes", genuine_node) == 1
    assert _pending("work_node_bindings", genuine_node) == 1

    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["nodes_converted"] == 1
    assert result["bindings_converted"] == 1
    assert result["remaining"] == 0

    def _claims(table, node_id):
        return json.loads(
            database.execute(
                f"SELECT claims_json FROM {table} WHERE node_id = ?", (node_id,)
            ).fetchone()["claims_json"]
        )

    # The false-positive row's claim bytes are untouched, in both
    # directions -- never rewritten, never misclassified, both tables.
    assert _claims("work_nodes", false_positive_node) == [quote_claim, case_claim]
    assert _claims("work_node_bindings", false_positive_node) == [
        quote_claim,
        case_claim,
    ]
    assert _pending("work_nodes", false_positive_node) == 0
    assert _pending("work_node_bindings", false_positive_node) == 0

    # The genuine claim converted exactly once, to the unique identity.
    assert _claims("work_nodes", genuine_node) == [expected_identity]
    assert _claims("work_node_bindings", genuine_node) == [expected_identity]
    assert _pending("work_nodes", genuine_node) == 0
    assert _pending("work_node_bindings", genuine_node) == 0

    # A replay on the SAME connection converts nothing further.
    replay = repair_worktree_identities(database, project_key=PROJECT)
    assert replay["nodes_converted"] == 0
    assert replay["bindings_converted"] == 0
    assert replay["remaining"] == 0

    # Convergent after a close/reopen too -- durable, not an artifact of
    # this connection's own cache or a still-open transaction.
    database.close()
    reopened = Database.open(tmp_path / "state.db")
    try:
        assert json.loads(
            reopened.execute(
                "SELECT claims_json FROM work_nodes WHERE node_id = ?",
                (false_positive_node,),
            ).fetchone()["claims_json"]
        ) == [quote_claim, case_claim]
        assert (
            reopened.execute(
                "SELECT claims_worktree_pending FROM work_nodes WHERE node_id = ?",
                (false_positive_node,),
            ).fetchone()["claims_worktree_pending"]
            == 0
        )
        assert (
            reopened.execute(
                "SELECT claims_worktree_pending FROM work_node_bindings "
                "WHERE node_id = ?",
                (false_positive_node,),
            ).fetchone()["claims_worktree_pending"]
            == 0
        )
        assert (
            reopened.execute(
                "SELECT claims_worktree_pending FROM work_nodes WHERE node_id = ?",
                (genuine_node,),
            ).fetchone()["claims_worktree_pending"]
            == 0
        )
        replay_after_reopen = repair_worktree_identities(reopened, project_key=PROJECT)
        assert replay_after_reopen["nodes_converted"] == 0
        assert replay_after_reopen["bindings_converted"] == 0
        assert replay_after_reopen["remaining"] == 0
    finally:
        reopened.close()


def test_repair_third_batch_transaction_work_bounded_by_terminal_pending_history(
    tmp_path,
):
    """Correction 1b5bd510 (P2) required test: SQLite progress (VM
    steps), measured strictly between the repair's OWN ``BEGIN
    IMMEDIATE`` and ``COMMIT``, for one call stays a small, roughly
    constant size regardless of how many TERMINAL (``done``) work_nodes/
    work_node_bindings rows already carry an unconverted raw
    ``worktree:`` claim ahead of a single still-live target in ``node_id``
    order -- the historical repro this correction fixes (VM steps 323 ->
    7,253 -> 35,253 growing with 10/1000/5000 terminal rows on the
    UNFIXED predicate/index). A row is retired (its claims_json is
    rewritten and it permanently leaves the pending projection) whether
    its node is live or terminal, so the batch's own indexed candidate
    set -- bounded by ``batch_size`` -- never grows with terminal
    history."""

    def seed_and_measure(db_path, terminal_count, batch_size=25):
        db = Database.open(db_path)
        try:
            now_iso = NOW.isoformat()
            with db.transaction() as connection:
                for i in range(terminal_count):
                    node_id = f"roadmap:aaa-term-{i:06d}"
                    raw_claims = [f"worktree:/legacy/term-{i}"]
                    claims_json = json.dumps(raw_claims, separators=(",", ":"))
                    pending = claims_worktree_pending(raw_claims)
                    connection.execute(
                        "INSERT INTO work_nodes(node_id, schema_version, "
                        "project_key, kind, issue_id, title, deliverable, "
                        "authorized, optional, state, owner_role, "
                        "claims_json, claims_worktree_pending, parked_reason, "
                        "created_at, updated_at) "
                        "VALUES (?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, "
                        "'done', NULL, ?, ?, NULL, ?, ?)",
                        (
                            node_id,
                            PROJECT,
                            node_id,
                            claims_json,
                            pending,
                            now_iso,
                            now_iso,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO work_node_bindings(node_id, "
                        "execution_node, completion_json, revision, "
                        "updated_at, scope_hash, claims_json, "
                        "claims_worktree_pending) VALUES "
                        "(?, ?, ?, 1, ?, 'placeholder', ?, ?)",
                        (
                            node_id,
                            f"issue:{node_id}",
                            json.dumps({"kind": "manual"}, separators=(",", ":")),
                            now_iso,
                            claims_json,
                            pending,
                        ),
                    )
            # One live target whose node_id sorts strictly AFTER every
            # terminal row seeded above ("aaa-term-*" < "zzz-target").
            seed_issue(db, "ZZZ-TARGET", state="in_development", project_key=PROJECT)
            lane = tmp_path / f"target-lane-{terminal_count}"
            lane.mkdir()
            seed_lease(db, issue_id="ZZZ-TARGET", path=lane, project_key=PROJECT)
            _seed_legacy_claim_node(
                db,
                node_id="roadmap:zzz-target",
                issue_id="ZZZ-TARGET",
                raw_path=str(lane),
                with_binding=True,
            )

            state = {"counting": False, "steps": 0}

            def trace(sql: str) -> None:
                text = sql.strip().upper()
                if text.startswith("BEGIN IMMEDIATE"):
                    state["counting"] = True
                elif text.startswith("COMMIT") or text.startswith("ROLLBACK"):
                    state["counting"] = False

            def progress() -> int:
                if state["counting"]:
                    state["steps"] += 1
                return 0

            db._connection.set_trace_callback(trace)
            db._connection.set_progress_handler(progress, 1)
            try:
                result = repair_worktree_identities(
                    db, batch_size=batch_size, project_key=PROJECT
                )
            finally:
                db._connection.set_progress_handler(None, 0)
                db._connection.set_trace_callback(None)
            return state["steps"], result
        finally:
            db.close()

    steps_10, result_10 = seed_and_measure(tmp_path / "term-10.db", 10)
    steps_1000, result_1000 = seed_and_measure(tmp_path / "term-1000.db", 1000)
    steps_5000, result_5000 = seed_and_measure(tmp_path / "term-5000.db", 5000)

    for result in (result_10, result_1000, result_5000):
        assert result["nodes_converted"] <= 25
        assert result["bindings_converted"] <= 25

    # Bounded: 500x more terminal history (10 -> 5000) does not inflate
    # one call's VM-step count anywhere close to proportionally -- it
    # stays within a small constant factor, never linear in history.
    assert steps_10 > 0
    assert steps_5000 < steps_10 * 5
    assert steps_1000 < steps_10 * 5


def test_repair_third_batch_project_scoped_bounded_by_other_project_pending_history(
    tmp_path,
):
    """Correction 4bb79c5b (P2) required test: SQLite progress (VM
    steps), measured strictly between the repair's OWN ``BEGIN
    IMMEDIATE`` and ``COMMIT``, for one PROJECT-SCOPED call stays a
    small, roughly constant size regardless of how many OTHER project's
    ``work_nodes``/``work_node_bindings`` rows already carry an
    unconverted raw ``worktree:`` claim -- the historical repro this
    correction fixes (232 -> 5,182 -> 25,182 VM steps growing with
    10/1,000/5,000 OTHER-PROJECT pending rows on the unfixed predicate,
    which keyed its indexes only ``(pending, node_id)`` with
    ``project_key`` as a residual filter walked in that same order).
    ONE target-project pending node and binding, seeded AFTER the other
    project's backlog, still converts on every call regardless of how
    large that unrelated backlog grows."""

    other_project = "other-project-vm-steps"

    def seed_and_measure(db_path, other_project_count, batch_size=25):
        db = Database.open(db_path)
        try:
            now_iso = NOW.isoformat()
            with db.transaction() as connection:
                for i in range(other_project_count):
                    node_id = f"roadmap:other-pending-{i:06d}"
                    raw_claims = [f"worktree:/other/pending-{i}"]
                    claims_json = json.dumps(raw_claims, separators=(",", ":"))
                    pending = claims_worktree_pending(raw_claims)
                    connection.execute(
                        "INSERT INTO work_nodes(node_id, schema_version, "
                        "project_key, kind, issue_id, title, deliverable, "
                        "authorized, optional, state, owner_role, "
                        "claims_json, claims_worktree_pending, parked_reason, "
                        "created_at, updated_at) "
                        "VALUES (?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, "
                        "'planned', NULL, ?, ?, NULL, ?, ?)",
                        (
                            node_id,
                            other_project,
                            node_id,
                            claims_json,
                            pending,
                            now_iso,
                            now_iso,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO work_node_bindings(node_id, "
                        "execution_node, completion_json, revision, "
                        "updated_at, scope_hash, claims_json, "
                        "claims_worktree_pending) VALUES "
                        "(?, ?, ?, 1, ?, 'placeholder', ?, ?)",
                        (
                            node_id,
                            f"issue:{node_id}",
                            json.dumps({"kind": "manual"}, separators=(",", ":")),
                            now_iso,
                            claims_json,
                            pending,
                        ),
                    )
            # ONE target-project pending node+binding, seeded AFTER the
            # other project's whole backlog above.
            seed_issue(db, "TARGET-VMSTEP", state="in_development", project_key=PROJECT)
            lane = tmp_path / f"vmstep-target-lane-{other_project_count}"
            lane.mkdir()
            seed_lease(db, issue_id="TARGET-VMSTEP", path=lane, project_key=PROJECT)
            _seed_legacy_claim_node(
                db,
                node_id="roadmap:vmstep-target",
                issue_id="TARGET-VMSTEP",
                raw_path=str(lane),
                with_binding=True,
            )

            state = {"counting": False, "steps": 0}

            def trace(sql: str) -> None:
                text = sql.strip().upper()
                if text.startswith("BEGIN IMMEDIATE"):
                    state["counting"] = True
                elif text.startswith("COMMIT") or text.startswith("ROLLBACK"):
                    state["counting"] = False

            def progress() -> int:
                if state["counting"]:
                    state["steps"] += 1
                return 0

            db._connection.set_trace_callback(trace)
            db._connection.set_progress_handler(progress, 1)
            try:
                result = repair_worktree_identities(
                    db, batch_size=batch_size, project_key=PROJECT
                )
            finally:
                db._connection.set_progress_handler(None, 0)
                db._connection.set_trace_callback(None)
            return state["steps"], result
        finally:
            db.close()

    steps_10, result_10 = seed_and_measure(tmp_path / "other-10.db", 10)
    steps_1000, result_1000 = seed_and_measure(tmp_path / "other-1000.db", 1000)
    steps_5000, result_5000 = seed_and_measure(tmp_path / "other-5000.db", 5000)

    for result in (result_10, result_1000, result_5000):
        assert result["nodes_converted"] == 1
        assert result["bindings_converted"] == 1
        assert result["remaining"] == 0

    # Bounded: 500x more OTHER-project pending history (10 -> 5000) does
    # not inflate one project-scoped call's VM-step count anywhere close
    # to proportionally -- it stays within a small constant factor,
    # never linear in the other project's own backlog size.
    assert steps_10 > 0
    assert steps_5000 < steps_10 * 5
    assert steps_1000 < steps_10 * 5


def test_repair_third_batch_binding_bounded_by_same_project_non_pending_history(
    tmp_path,
):
    """Correction 3f756037 (P3) required test: a project-scoped call's
    BINDING discovery stays a small, roughly constant VM-step cost
    regardless of how many of the TARGET project's OWN nodes/bindings
    already exist and are NOT pending -- the defect this correction
    fixes. The prior design (correction 4bb79c5b P2) discovered a
    project's candidate binding node_ids by walking ``work_nodes``' own
    project-ordered index, CROSS JOINed onto ``work_node_bindings``'
    pending flag: every one of the project's OWN non-pending nodes,
    sorted ahead of the one pending target in ``node_id`` order, was
    still visited before the pending binding was ever reached -- cost
    proportional to the project's own total (mostly non-pending) node
    history, not to its pending count. ``work_node_bindings`` now
    durably carries its own ``project_key`` with a matching partial
    index, so discovery seeks directly to the pending row regardless of
    how many non-pending same-project rows sort ahead of it.

    Unlike the sibling VM-step tests above (measured strictly inside
    the repair's own ``BEGIN IMMEDIATE``/``COMMIT``), the fixed binding
    discovery runs entirely in autocommit BEFORE that transaction even
    opens -- so this measures VM steps across the WHOLE
    ``repair_worktree_identities`` call, the only window that actually
    covers the discovery query this correction targets."""

    def seed_and_measure(db_path, non_pending_count, batch_size=25):
        db = Database.open(db_path)
        try:
            now_iso = NOW.isoformat()
            with db.transaction() as connection:
                for i in range(non_pending_count):
                    node_id = f"roadmap:aaa-clean-{i:06d}"
                    connection.execute(
                        "INSERT INTO work_nodes(node_id, schema_version, "
                        "project_key, kind, issue_id, title, deliverable, "
                        "authorized, optional, state, owner_role, "
                        "claims_json, claims_worktree_pending, parked_reason, "
                        "created_at, updated_at) "
                        "VALUES (?, 1, ?, 'roadmap', NULL, ?, NULL, 1, 0, "
                        "'running', NULL, '[]', 0, NULL, ?, ?)",
                        (node_id, PROJECT, node_id, now_iso, now_iso),
                    )
                    connection.execute(
                        "INSERT INTO work_node_bindings(node_id, "
                        "execution_node, completion_json, revision, "
                        "updated_at, scope_hash, claims_json, "
                        "claims_worktree_pending, project_key) VALUES "
                        "(?, ?, ?, 1, ?, 'placeholder', '[]', 0, ?)",
                        (
                            node_id,
                            f"issue:{node_id}",
                            json.dumps({"kind": "manual"}, separators=(",", ":")),
                            now_iso,
                            PROJECT,
                        ),
                    )
            # One live, pending target whose node_id sorts strictly AFTER
            # every non-pending row seeded above ("aaa-clean-*" <
            # "zzz-clean-target"), so the OLD node-ordered CROSS JOIN
            # discovery would have visited every one of them first.
            seed_issue(
                db, "ZZZ-CLEAN-TARGET", state="in_development", project_key=PROJECT
            )
            lane = tmp_path / f"clean-target-lane-{non_pending_count}"
            lane.mkdir()
            seed_lease(db, issue_id="ZZZ-CLEAN-TARGET", path=lane, project_key=PROJECT)
            _seed_legacy_claim_node(
                db,
                node_id="roadmap:zzz-clean-target",
                issue_id="ZZZ-CLEAN-TARGET",
                raw_path=str(lane),
                with_binding=True,
                project_key=PROJECT,
            )

            steps = {"count": 0}

            def progress() -> int:
                steps["count"] += 1
                return 0

            # Counts VM steps for the ENTIRE call, not just the write
            # transaction: the binding discovery this correction fixes
            # runs in autocommit, before any ``BEGIN IMMEDIATE`` opens.
            db._connection.set_progress_handler(progress, 1)
            try:
                result = repair_worktree_identities(
                    db, batch_size=batch_size, project_key=PROJECT
                )
            finally:
                db._connection.set_progress_handler(None, 0)
            return steps["count"], result
        finally:
            db.close()

    steps_10, result_10 = seed_and_measure(tmp_path / "clean-10.db", 10)
    steps_1000, result_1000 = seed_and_measure(tmp_path / "clean-1000.db", 1000)
    steps_5000, result_5000 = seed_and_measure(tmp_path / "clean-5000.db", 5000)

    for result in (result_10, result_1000, result_5000):
        assert result["nodes_converted"] == 1
        assert result["bindings_converted"] == 1
        assert result["remaining"] == 0

    # Bounded: 500x more same-project NON-PENDING node/binding history
    # (10 -> 5000) does not inflate the call's VM-step count anywhere
    # close to proportionally -- it stays within a small constant
    # factor, never linear in the project's own non-pending history.
    assert steps_10 > 0
    assert steps_5000 < steps_10 * 5
    assert steps_1000 < steps_10 * 5


# --- INFRA-371 correction 34c0d70b (Sol packets 1, 5 and 6) ------------------
# One resolved checkout per write (composed backfill), typed operational
# refusals instead of wt:legacy, and the indexed reseed authority.


def _retarget_symlink(alias: Path, target: Path) -> None:
    alias.unlink()
    alias.symlink_to(target, target_is_directory=True)


def _lease_identity_row(database, lease_id: str):
    return database.execute(
        "SELECT worktree_identity, checkout_key FROM worktree_leases "
        "WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()


def _packet_identity_row(database, packet_id: str):
    return database.execute(
        "SELECT worktree_identity, checkout_key FROM subagent_packets "
        "WHERE packet_id = ?",
        (packet_id,),
    ).fetchone()


def _event_count(database) -> int:
    return int(database.scalar("SELECT COUNT(*) FROM events"))


def test_composed_backfill_symlink_retarget_before_cas_refuses_checkout_moved(
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction 34c0d70b (packet 1, critical), required test 2, the
    composed backfill half: ``backfill_worktree_identities_in`` (shared
    verbatim by ``bind_node_in``/``transfer_resources_in``/
    ``upsert_node_in``) used to compute a NULL row's identity through
    ``worktree_identity_or_legacy`` and then its ``checkout_key``
    through a SECOND ``_resolve_checkout_path`` + realpath. Both now
    come from one ``resolve_legacy_row_checkout_in`` resolution, and a
    symlink retarget between that resolution and the row CAS is caught
    by ``revalidate_resolved_checkout``: ``CheckoutMoved`` propagates
    out of the caller's own transaction -- directly, and through the
    PRODUCTION ``WorkGraphStore.upsert_node`` composed boundary -- with
    zero identity/key/event/node writes. The replay converts the row to
    ONE coherent pair for whichever checkout the alias names then."""

    checkout_a = tmp_path / "composed-a"
    checkout_a.mkdir()
    checkout_b = tmp_path / "composed-b"
    checkout_b.mkdir()
    alias = tmp_path / "composed-alias"
    alias.symlink_to(checkout_a, target_is_directory=True)
    seed_issue(database, "INFRA-9800", state="in_development")
    seed_lease(database, issue_id="INFRA-9800", path=alias, worktree_identity=None)

    original = graph_lifecycle.resolve_checkout_for_write
    retarget = {"armed": False}

    def resolve_then_retarget(connection, path, compute, **kwargs):
        resolved = original(connection, path, compute, **kwargs)
        if retarget["armed"]:
            retarget["armed"] = False
            _retarget_symlink(alias, checkout_b)
        return resolved

    monkeypatch.setattr(
        graph_lifecycle, "resolve_checkout_for_write", resolve_then_retarget
    )

    # (a) the shared composed function on a caller's own transaction.
    retarget["armed"] = True
    with (
        pytest.raises(graph_lifecycle.CheckoutMoved) as excinfo,
        database.transaction() as connection,
    ):
        backfill_worktree_identities_in(
            connection, PROJECT, limit=graph_lifecycle._COMPOSED_BACKFILL_LIMIT
        )
    assert excinfo.value.code == "checkout_moved"
    assert tuple(_lease_identity_row(database, "lease-INFRA-9800")) == (None, None)
    assert _event_count(database) == 0
    assert database.scalar("SELECT COUNT(*) FROM worktree_identity_reseeds") == 0

    # (b) the PRODUCTION composed boundary ``upsert_node_in`` rolls back
    # with it: no node, no identity, no event.
    _retarget_symlink(alias, checkout_a)
    retarget["armed"] = True
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    with pytest.raises(graph_lifecycle.CheckoutMoved):
        store.upsert_node(
            node_id="roadmap:composed-moved",
            project_key=PROJECT,
            title="Composed Moved",
        )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM work_nodes WHERE node_id = 'roadmap:composed-moved'"
        )
        == 0
    )
    assert tuple(_lease_identity_row(database, "lease-INFRA-9800")) == (None, None)
    assert _event_count(database) == 0

    # (c) replay: the alias now names B; the row converts ONCE to B's
    # coherent pair.
    store.upsert_node(
        node_id="roadmap:composed-moved", project_key=PROJECT, title="Composed Moved"
    )
    row = _lease_identity_row(database, "lease-INFRA-9800")
    identity_b = compute_worktree_identity(str(checkout_b))
    assert compute_worktree_identity(str(checkout_a)) != identity_b
    assert row["worktree_identity"] == identity_b
    assert row["checkout_key"] == os.path.realpath(str(checkout_b))


def _break_git_head(checkout: Path) -> bytes:
    head = checkout / ".git" / "HEAD"
    original = head.read_bytes()
    head.write_bytes(b"not a ref\n")
    return original


def test_composed_backfill_git_failure_refuses_operational_and_replay_converts_to_phys(
    database: Database, tmp_path: Path
) -> None:
    """Sol correction 34c0d70b (packet 5, important), required tests 1
    and 2, the composed-boundary half: an EXISTING git checkout whose
    ``git rev-parse`` exits non-zero (a temporarily broken ``.git/HEAD``)
    used to be stamped ``wt:legacy:<row_id>`` by the composed backfill
    -- permanently, since replay's CAS selects NULL rows only. It now
    refuses typed (``WorktreeIdentityOperationalRefusal``,
    ``code == worktree_identity_operational``) out of the PRODUCTION
    ``WorkGraphStore.upsert_node`` composed boundary with zero
    identity/key/event/node writes and the row left NULL; once
    ``.git/HEAD`` is repaired, ordinary replay converts the SAME row to
    ``wt:phys`` with its matching ``checkout_key`` exactly once."""

    checkout = tmp_path / "composed-broken-head"
    _init_repo(checkout)
    expected = compute_git_worktree_identity(str(checkout))
    seed_issue(database, "INFRA-9801", state="in_development")
    seed_packet(
        database,
        "pkt-composed-broken-head",
        issue_id="INFRA-9801",
        state="planned",
        worktree=str(checkout),
        worktree_identity=None,
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)

    original_head = _break_git_head(checkout)
    with pytest.raises(graph_lifecycle.WorktreeIdentityOperationalRefusal) as excinfo:
        store.upsert_node(
            node_id="roadmap:composed-broken", project_key=PROJECT, title="Broken"
        )
    assert excinfo.value.code == "worktree_identity_operational"
    assert excinfo.value.row_id == "pkt-composed-broken-head"
    assert "wt:legacy" not in (
        _packet_identity_row(database, "pkt-composed-broken-head")["worktree_identity"]
        or ""
    )
    assert tuple(_packet_identity_row(database, "pkt-composed-broken-head")) == (
        None,
        None,
    )
    assert _event_count(database) == 0
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM work_nodes WHERE node_id = 'roadmap:composed-broken'"
        )
        == 0
    )

    (checkout / ".git" / "HEAD").write_bytes(original_head)
    store.upsert_node(
        node_id="roadmap:composed-broken", project_key=PROJECT, title="Broken"
    )
    row = _packet_identity_row(database, "pkt-composed-broken-head")
    assert row["worktree_identity"] == expected
    assert row["checkout_key"] == os.path.realpath(str(checkout))

    def identity_events() -> int:
        return int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type LIKE "
                "'%identity_reseeded'"
            )
        )

    identity_events_after = identity_events()
    # Replay: nothing further to convert, no further identity event
    # (the upsert's own ``work_node`` event is the only new one).
    store.upsert_node(
        node_id="roadmap:composed-broken", project_key=PROJECT, title="Broken"
    )
    assert tuple(_packet_identity_row(database, "pkt-composed-broken-head")) == tuple(
        row
    )
    assert identity_events() == identity_events_after


def test_composed_backfill_marker_read_failure_refuses_operational_never_legacy(
    database: Database, tmp_path: Path
) -> None:
    """Packet 5, the marker-I/O half through ``backfill_worktree_
    identities_in``: an existing plain checkout whose identity marker
    cannot be read (a directory sits where the marker file was) is an
    operational failure -- typed refusal, row NULL, zero writes -- and
    once the marker is restored the replay converts to the ORIGINAL
    ``wt:phys`` identity."""

    lane = tmp_path / "composed-marker-read"
    lane.mkdir()
    expected = compute_worktree_identity(str(lane))
    marker = lane / ".hermes-worktree-identity"
    aside = tmp_path / "marker-aside"
    marker.rename(aside)
    marker.mkdir()
    seed_issue(database, "INFRA-9802", state="in_development")
    seed_lease(database, issue_id="INFRA-9802", path=lane, worktree_identity=None)

    with (
        pytest.raises(graph_lifecycle.WorktreeIdentityOperationalRefusal) as excinfo,
        database.transaction() as connection,
    ):
        backfill_worktree_identities_in(connection, PROJECT)
    assert excinfo.value.code == "worktree_identity_operational"
    assert tuple(_lease_identity_row(database, "lease-INFRA-9802")) == (None, None)
    assert _event_count(database) == 0

    marker.rmdir()
    aside.rename(marker)
    with database.transaction() as connection:
        assert backfill_worktree_identities_in(connection, PROJECT) == 1
    row = _lease_identity_row(database, "lease-INFRA-9802")
    assert row["worktree_identity"] == expected
    assert row["checkout_key"] == os.path.realpath(str(lane))


def test_legacy_only_for_positively_absent_or_unanchored_paths(
    database: Database, tmp_path: Path
) -> None:
    """Packet 5, required test 3: ``wt:legacy:<row_id>`` is written for
    EXACTLY two durably-evidenced cases -- a positively missing absolute
    path (including a dangling symlink) and a relative path with no
    repository root to anchor it -- and for nothing else. An
    unobservable path (a permission failure on the way to it) is NOT
    proven absent and refuses operationally instead."""

    missing = tmp_path / "never-materialized"
    dangling = tmp_path / "dangling-alias"
    dangling.symlink_to(missing, target_is_directory=True)
    with database.transaction() as connection:
        absent = graph_lifecycle.resolve_legacy_row_checkout_in(
            connection, PROJECT, str(missing), "row-absent"
        )
        via_dangling = graph_lifecycle.resolve_legacy_row_checkout_in(
            connection, PROJECT, str(dangling), "row-dangling"
        )
        # No ``project_teams`` row for PROJECT: nothing to anchor against.
        unanchored = graph_lifecycle.resolve_legacy_row_checkout_in(
            connection, PROJECT, "relative/lane", "row-relative"
        )
    for resolution, row_id in (
        (absent, "row-absent"),
        (via_dangling, "row-dangling"),
        (unanchored, "row-relative"),
    ):
        assert resolution.identity == format_legacy_worktree_identity(row_id)
        assert resolution.checkout_key is None
        assert resolution.reconciled_from == ()
        assert resolution.resolved is None

    # Through the composed backfill, end to end: the same two cases and
    # nothing else are stamped legacy.
    seed_issue(database, "INFRA-9803", state="in_development")
    seed_lease(database, issue_id="INFRA-9803", path=missing, worktree_identity=None)
    seed_issue(database, "INFRA-9804", state="in_development")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, updated_at) "
            "VALUES ('lease-INFRA-9804', ?, 'INFRA-9804', '/repo', "
            "'relative/lane', 'feature/x', 'origin', 'leased', ?, ?)",
            (PROJECT, NOW.isoformat(), NOW.isoformat()),
        )
    with database.transaction() as connection:
        assert backfill_worktree_identities_in(connection, PROJECT) == 2
    assert tuple(_lease_identity_row(database, "lease-INFRA-9803")) == (
        "wt:legacy:lease-INFRA-9803",
        None,
    )
    assert tuple(_lease_identity_row(database, "lease-INFRA-9804")) == (
        "wt:legacy:lease-INFRA-9804",
        None,
    )

    if os.geteuid() != 0:
        # An unobservable path: the parent is unsearchable, so ``stat``
        # fails with EACCES -- not proof of absence.
        locked = tmp_path / "locked"
        locked.mkdir()
        inner = locked / "lane"
        inner.mkdir()
        locked.chmod(0o000)
        try:
            with (
                database.transaction() as connection,
                pytest.raises(graph_lifecycle.WorktreeIdentityOperationalRefusal),
            ):
                graph_lifecycle.resolve_legacy_row_checkout_in(
                    connection, PROJECT, str(inner), "row-locked"
                )
        finally:
            locked.chmod(0o755)


def test_lifecycle_documentation_names_phys_vocabulary_and_repair_recovery() -> None:
    """Packet 5, required test 3 (documentation assertions):
    ``docs/graph-lifecycle-implementation.md`` names the real
    ``wt:phys:`` vocabulary, the two exact ``wt:legacy:`` cases, the
    operational refusal and its real recovery operation
    (``work-graph repair-worktree-identities``), and no longer promises
    the obsolete ``wt:git:``/``wt:path:`` identities or a forced legacy
    reclassification."""

    docs_dir = Path(__file__).resolve().parents[1] / "docs"
    docs = (docs_dir / "graph-lifecycle-implementation.md").read_text(encoding="utf-8")
    assert "wt:phys:<uuid>" in docs
    assert "wt:issue:<ISSUE-ID>" in docs
    assert "`wt:git:`/`wt:path:` forms no longer exist" in docs
    assert "compute a real `wt:git:`" not in docs
    assert "positively absent" in docs
    assert "no repository root to anchor it" in docs
    assert "worktree_identity_operational" in docs
    assert "checkout_moved" in docs
    assert "rerun `work-graph repair-worktree-identities`" in docs
    assert "no forced\nreclassification" in docs or "no forced reclassification" in docs
    assert "resolve_checkout_for_write" in docs


# --- Packet 6: the indexed reseed authority ------------------------------------


def test_reseed_dedupe_authority_is_an_indexed_primary_key_lookup(database) -> None:
    """Packet 6, required test 1 (query plan): the reconciliation
    projection ``worktree_identity_reseeds`` (migration 0124) is keyed
    by ``worktree_identity`` -- its PRIMARY KEY's automatic unique
    index is what the dedupe INSERT's conflict check, and any lookup by
    identity, seek through: a keyed ``SEARCH``, never ``SCAN``. The
    prior authority -- ``json_extract`` over ``events.payload_json`` --
    is a full ``SCAN events`` on the same database, which is exactly
    what Sol measured growing with global event history."""

    connection = database._connection
    plan = _explain_query_plan(
        connection,
        "SELECT event_id FROM worktree_identity_reseeds WHERE worktree_identity = ?",
        ("wt:phys:probe",),
    )
    assert "SEARCH worktree_identity_reseeds" in plan
    assert "sqlite_autoindex_worktree_identity_reseeds_1" in plan
    assert "SCAN" not in plan

    old_plan = _explain_query_plan(
        connection,
        "SELECT 1 FROM events WHERE event_type IN (?, ?) AND "
        "json_extract(payload_json, '$.worktree_identity') = ? LIMIT 1",
        (*graph_lifecycle._IDENTITY_RESEEDED_EVENT_TYPES, "wt:phys:probe"),
    )
    assert "SCAN events" in old_plan


def _seed_unrelated_reseed_history(db: Database, count: int) -> None:
    """``count`` unrelated ``identity_reseeded`` events (alternating
    lease/packet types, each for its OWN distinct identity) journaled
    through the production ``_append_identity_reseeded`` -- so the
    projection holds ``count`` rows too -- plus ``count`` unrelated
    events of another type, the history the OLD dedupe scanned."""

    with db.transaction() as connection:
        for i in range(count):
            lease_side = i % 2 == 0
            graph_lifecycle._append_identity_reseeded(
                connection,
                event_type=(
                    "worktree.identity_reseeded"
                    if lease_side
                    else "subagent_packet.identity_reseeded"
                ),
                aggregate_type="worktree_lease" if lease_side else "subagent_packet",
                aggregate_id=f"unrelated-{i:06d}",
                path=f"/other/unrelated-{i:06d}",
                identity=format_phys_worktree_identity(f"{i:032x}"),
                sources=[f"worktree_leases:lease-unrelated-{i:06d}"],
            )
            EventStore(connection).append(
                connection,
                EventInput(
                    event_type="worktree.registered",
                    aggregate_type="worktree_lease",
                    aggregate_id=f"unrelated-{i:06d}",
                    payload={"path": f"/other/unrelated-{i:06d}"},
                ),
            )


def _count_writer_vm_steps(db: Database, operation) -> int:
    state = {"counting": False, "steps": 0}

    def trace(sql: str) -> None:
        text = sql.strip().upper()
        if text.startswith("BEGIN IMMEDIATE"):
            state["counting"] = True
        elif text.startswith("COMMIT") or text.startswith("ROLLBACK"):
            state["counting"] = False

    def progress() -> int:
        if state["counting"]:
            state["steps"] += 1
        return 0

    db._connection.set_trace_callback(trace)
    db._connection.set_progress_handler(progress, 1)
    try:
        operation()
    finally:
        db._connection.set_progress_handler(None, 0)
        db._connection.set_trace_callback(None)
    return state["steps"]


def test_reseed_writer_transactions_vm_steps_stay_constant_as_event_history_grows(
    tmp_path: Path,
) -> None:
    """Packet 6, required test 1 (VM steps): a packet-create AND a
    lease-register writer transaction that each genuinely RESEED (a
    fresh marker minted from the ONE durable seed, so
    ``_append_identity_reseeded`` runs its dedupe check inside the
    writer's own ``BEGIN IMMEDIATE``) cost a small, constant number of
    SQLite VM steps at 10, 1,000 and 5,000 unrelated events -- Sol
    measured 5,074/9,034/25,034 for the old ``json_extract`` scan.
    Reuses the counting harness of
    ``test_create_writer_transaction_realpath_and_vm_steps_bounded_by_unrelated_rows``."""

    def seed_and_measure(db_path: Path, other_count: int) -> tuple[int, int]:
        db = Database.open(db_path)
        try:
            _seed_unrelated_reseed_history(db, other_count)

            # Packet side: a live LEASE durably names identity X for a
            # checkout whose marker is absent -> create reseeds from it.
            packet_lane = tmp_path / f"vm-packet-lane-{other_count}"
            packet_lane.mkdir()
            seed_x = format_phys_worktree_identity(f"{other_count:032x}"[::-1])
            seed_issue(db, f"VM-SEED-LEASE-{other_count}", state="in_development")
            seed_lease(
                db,
                issue_id=f"VM-SEED-LEASE-{other_count}",
                path=packet_lane,
                worktree_identity=seed_x,
            )
            seed_issue(db, f"VM-PACKET-{other_count}", state="in_development")
            packets = SubagentPackets(
                db,
                events=EventStore(db),
                now=lambda: NOW,
                worktree_identity=compute_worktree_identity,
            )
            created: list = []
            packet_steps = _count_writer_vm_steps(
                db,
                lambda: created.append(
                    packets.create(
                        issue_id=f"VM-PACKET-{other_count}",
                        project_key=PROJECT,
                        cell_id="cell-1",
                        session_id="session-1",
                        generation=1,
                        model_tier="sonnet",
                        effort="medium",
                        allowed_files=("src/hermes_orchestrator/foo.py",),
                        worktree=str(packet_lane),
                        red_test="tests/test_foo.py::test_red",
                        verification=("uv run pytest tests/test_foo.py -q",),
                        invariants="never touch bar.py",
                        resource_note="single worker",
                    )
                ),
            )
            assert created[0].worktree_identity == seed_x
            assert (
                db.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = "
                    "'subagent_packet.identity_reseeded' AND aggregate_id = ?",
                    (created[0].packet_id,),
                )
                == 1
            )

            # Lease side: a live PACKET durably names identity Y for a
            # second checkout whose marker is absent -> register reseeds.
            lease_lane = tmp_path / f"vm-lease-lane-{other_count}"
            lease_lane.mkdir()
            seed_y = format_phys_worktree_identity(f"{other_count + 7:032x}"[::-1])
            seed_issue(db, f"VM-SEED-PACKET-{other_count}", state="in_development")
            seed_packet(
                db,
                f"pkt-vm-seed-{other_count}",
                issue_id=f"VM-SEED-PACKET-{other_count}",
                state="planned",
                worktree=str(lease_lane),
                worktree_identity=seed_y,
            )
            with db.transaction() as connection:
                connection.execute(
                    "UPDATE subagent_packets SET checkout_key = ? WHERE packet_id = ?",
                    (os.path.realpath(str(lease_lane)), f"pkt-vm-seed-{other_count}"),
                )
            leases = WorktreeLeases(
                db,
                EventStore(db),
                now=lambda: NOW,
                worktree_identity=compute_worktree_identity,
            )
            registered: list = []
            lease_steps = _count_writer_vm_steps(
                db,
                lambda: registered.append(
                    leases.register(
                        WorktreeLeaseInput(
                            project_key=PROJECT,
                            issue_id=f"VM-LEASE-{other_count}",
                            repo_path=str(tmp_path),
                            path=str(lease_lane),
                            branch="feature/vm",
                            remote="origin",
                        )
                    )
                ),
            )
            assert registered[0].worktree_identity == seed_y
            assert (
                db.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = "
                    "'worktree.identity_reseeded' AND aggregate_id = ?",
                    (registered[0].lease_id,),
                )
                == 1
            )
            return packet_steps, lease_steps
        finally:
            db.close()

    packet_10, lease_10 = seed_and_measure(tmp_path / "reseed-vm-10.db", 10)
    packet_1000, lease_1000 = seed_and_measure(tmp_path / "reseed-vm-1000.db", 1000)
    packet_5000, lease_5000 = seed_and_measure(tmp_path / "reseed-vm-5000.db", 5000)

    assert packet_10 > 0 and lease_10 > 0
    # A small constant: 500x more unrelated events (10 -> 5,000) leaves
    # each writer transaction within a few B-tree-depth steps of its
    # 10-event cost -- nowhere near the old scan's 5x growth.
    assert packet_5000 <= packet_10 * 1.2
    assert packet_1000 <= packet_10 * 1.2
    assert lease_5000 <= lease_10 * 1.2
    assert lease_1000 <= lease_10 * 1.2


def test_racing_packet_and_lease_reseed_writers_journal_one_event_across_reopen(
    tmp_path: Path,
) -> None:
    """Packet 6, required test 2: a packet writer and a lease writer,
    each on its OWN real connection to the same database file, race to
    reseed the identical checkout (one live packet row durably names
    identity X; the marker is absent). Whichever commits first appends
    the ONE ``identity_reseeded`` event and its projection row; the
    other reads the now-installed marker with its pending sidecar,
    reports reseed evidence too, and its own ``INSERT OR IGNORE`` finds
    the identity already journaled -- zero further events, and it
    removes the sidecar. A retry through a genuine close/reopen still
    finds exactly one durable event."""

    db_path = tmp_path / "race-reseed.db"
    lane = tmp_path / "race-lane"
    lane.mkdir()
    seed_x = format_phys_worktree_identity("cccccccccccccccccccccccccccccccc")
    setup = Database.open(db_path)
    try:
        seed_issue(setup, "RACE-SEED", state="in_development")
        seed_packet(
            setup,
            "pkt-race-seed",
            issue_id="RACE-SEED",
            state="planned",
            worktree=str(lane),
            worktree_identity=seed_x,
        )
        with setup.transaction() as connection:
            connection.execute(
                "UPDATE subagent_packets SET checkout_key = ? WHERE packet_id = ?",
                (os.path.realpath(str(lane)), "pkt-race-seed"),
            )
        seed_issue(setup, "RACE-PACKET", state="in_development")
        seed_issue(setup, "RACE-LEASE", state="in_development")
    finally:
        setup.close()
    assert not (lane / ".hermes-worktree-identity").exists()

    errors: list[BaseException] = []
    start = threading.Barrier(2, timeout=5)

    def run_packet() -> None:
        db = Database.open(db_path, busy_timeout_ms=5000)
        try:
            packets = SubagentPackets(
                db,
                events=EventStore(db),
                now=lambda: NOW,
                worktree_identity=compute_worktree_identity,
            )
            start.wait()
            packets.create(
                issue_id="RACE-PACKET",
                project_key=PROJECT,
                cell_id="cell-1",
                session_id="session-1",
                generation=1,
                model_tier="sonnet",
                effort="medium",
                allowed_files=("src/hermes_orchestrator/foo.py",),
                worktree=str(lane),
                red_test="tests/test_foo.py::test_red",
                verification=("uv run pytest tests/test_foo.py -q",),
                invariants="never touch bar.py",
                resource_note="single worker",
            )
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)
        finally:
            db.close()

    def run_lease() -> None:
        db = Database.open(db_path, busy_timeout_ms=5000)
        try:
            leases = WorktreeLeases(
                db,
                EventStore(db),
                now=lambda: NOW,
                worktree_identity=compute_worktree_identity,
            )
            start.wait()
            leases.register(
                WorktreeLeaseInput(
                    project_key=PROJECT,
                    issue_id="RACE-LEASE",
                    repo_path=str(tmp_path),
                    path=str(lane),
                    branch="feature/race",
                    remote="origin",
                )
            )
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)
        finally:
            db.close()

    threads = [
        threading.Thread(target=run_packet),
        threading.Thread(target=run_lease),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert not any(thread.is_alive() for thread in threads)
    assert not errors, errors

    def reseed_events(db: Database) -> list:
        return db.execute(
            "SELECT event_type, payload_json FROM events WHERE event_type IN "
            "('worktree.identity_reseeded', 'subagent_packet.identity_reseeded')"
        ).fetchall()

    reopened = Database.open(db_path)
    try:
        assert (
            reopened.execute(
                "SELECT worktree_identity FROM subagent_packets "
                "WHERE issue_id = 'RACE-PACKET'"
            ).fetchone()["worktree_identity"]
            == seed_x
        )
        assert (
            reopened.execute(
                "SELECT worktree_identity FROM worktree_leases "
                "WHERE issue_id = 'RACE-LEASE'"
            ).fetchone()["worktree_identity"]
            == seed_x
        )
        events = reseed_events(reopened)
        assert len(events) == 1
        assert json.loads(events[0]["payload_json"])["worktree_identity"] == seed_x
        projection = reopened.execute(
            "SELECT worktree_identity, event_id FROM worktree_identity_reseeds"
        ).fetchall()
        assert [row["worktree_identity"] for row in projection] == [seed_x]
        assert projection[0]["event_id"] == reopened.execute(
            "SELECT event_id FROM events WHERE event_type IN "
            "('worktree.identity_reseeded', 'subagent_packet.identity_reseeded')"
        ).fetchone()["event_id"]

        # A retry after reopen -- one more ordinary packet at the same
        # checkout -- journals nothing further and leaves no sidecar.
        seed_issue(reopened, "RACE-RETRY", state="in_development")
        retry = SubagentPackets(
            reopened,
            events=EventStore(reopened),
            now=lambda: NOW,
            worktree_identity=compute_worktree_identity,
        ).create(
            issue_id="RACE-RETRY",
            project_key=PROJECT,
            cell_id="cell-1",
            session_id="session-1",
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=("src/hermes_orchestrator/foo.py",),
            worktree=str(lane),
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="never touch bar.py",
            resource_note="single worker",
        )
        assert retry.worktree_identity == seed_x
        assert len(reseed_events(reopened)) == 1
        sidecar = Path(
            graph_lifecycle.reseed_evidence_path(
                str(lane / ".hermes-worktree-identity")
            )
        )
        assert not sidecar.exists()
    finally:
        reopened.close()


def test_repair_reseed_records_projection_so_a_later_live_boundary_dedupes(
    database: Database, tmp_path: Path
) -> None:
    """Packet 6: the standalone repair / composed backfill append their
    per-row reseed events unconditionally (their CAS is the one-shot
    guard) but still record the projection row, so a LATER live write
    boundary reseeding the identical identity -- after the marker is
    lost again -- finds it journaled and appends nothing, exactly as
    the old cross-type event scan would have found the repair's event."""

    lane = tmp_path / "repair-projection-lane"
    lane.mkdir()
    seed_x = format_phys_worktree_identity("dddddddddddddddddddddddddddddddd")
    seed_issue(database, "INFRA-9810", state="in_development")
    seed_lease(database, issue_id="INFRA-9810", path=lane, worktree_identity=seed_x)
    seed_issue(database, "INFRA-9811", state="in_development")
    seed_packet(
        database,
        "pkt-repair-projection",
        issue_id="INFRA-9811",
        state="planned",
        worktree=str(lane),
        worktree_identity=None,
    )
    result = repair_worktree_identities(database, project_key=PROJECT)
    assert result["packets_converted"] == 1
    assert _packet_identity_row(database, "pkt-repair-projection")[
        "worktree_identity"
    ] == seed_x
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM worktree_identity_reseeds "
            "WHERE worktree_identity = ?",
            (seed_x,),
        )
        == 1
    )

    # The marker is lost again; a live packet create reseeds from the
    # same durable evidence and finds the identity already journaled.
    (lane / ".hermes-worktree-identity").unlink()
    seed_issue(database, "INFRA-9812", state="in_development")
    packets = SubagentPackets(
        database,
        events=EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_worktree_identity,
    )
    packet = packets.create(
        issue_id="INFRA-9812",
        project_key=PROJECT,
        cell_id="cell-1",
        session_id="session-1",
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree=str(lane),
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    assert packet.worktree_identity == seed_x
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('worktree.identity_reseeded', 'subagent_packet.identity_reseeded')"
        )
        == 1
    )
    assert not Path(
        graph_lifecycle.reseed_evidence_path(str(lane / ".hermes-worktree-identity"))
    ).exists()


# -- INFRA-371 correction 34c0d70b, packets 2 and 4 ----------------------------
#
# One symmetric, transaction-local exclusive-worktree authority
# (``graph_lifecycle._exclusive_holders_in``) shared by ``bind_node_in``
# (initial bind AND renewal), ``transfer_resources_in`` and
# ``WorktreeLeases.register_in``.


def _event_count(database, *event_types: str) -> int:
    if not event_types:
        return database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    placeholders = ",".join("?" * len(event_types))
    return database.execute(
        f"SELECT COUNT(*) FROM events WHERE event_type IN ({placeholders})",
        event_types,
    ).fetchone()[0]


def _lease_rows(database, issue_id: str):
    return [
        dict(row)
        for row in database.execute(
            "SELECT lease_id, issue_id, path, state, worktree_identity "
            "FROM worktree_leases WHERE issue_id = ? ORDER BY lease_id",
            (issue_id,),
        ).fetchall()
    ]


def _production_leases(database):
    return WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )


def _lease_request(*, issue_id: str, repo: Path, path: Path) -> WorktreeLeaseInput:
    return WorktreeLeaseInput(
        project_key=PROJECT,
        issue_id=issue_id,
        repo_path=str(repo),
        path=str(path),
        branch=f"feature/{issue_id.lower()}",
        remote="origin",
    )


def _seed_terminal_holder_row(database, *, node: str, issue: str, claims: list[str]):
    """A binding whose issue is already terminal (``done``) holding
    ``claims`` -- the historical shape a terminal holder leaves behind
    (its ``claims_json`` is never cleared by completion)."""

    seed_binding(database, node=node, issue=issue, claims=claims, state="done")


def _transfer(database, *, source, destination, resources, owner, **revisions):
    return transfer_resources(
        database,
        project_key=PROJECT,
        source_node=source,
        destination_node=destination,
        resources=resources,
        expected_source_revision=revisions.get("source_revision", 1),
        expected_destination_revision=revisions.get("destination_revision", 1),
        expected_source_owner=owner,
        by="lead",
        now=NOW,
    )


# -- packet 2: transfer_resources_in vs live leases ----------------------------


@pytest.mark.parametrize(
    ("holder", "expected_reason"),
    [
        ("reserved_packet", "conflicting_reservation"),
        ("returned_packet", "conflicting_reservation"),
        ("live_binding", "resource_overlap"),
        ("terminal_binding", None),
        ("same_issue_lease", None),
        ("other_issue_lease", "worktree_held_by_lease"),
    ],
)
def test_transfer_exclusive_holder_matrix_refuses_typed_or_commits(
    database, holder, expected_reason
):
    """Packet 2, required test 2: every holder class of the transferred
    exclusive identity, each with its documented typed reason -- a
    reserved or returned packet (``conflicting_reservation``), another
    live binding (``resource_overlap``), ANOTHER issue's live lease
    (``worktree_held_by_lease``, the class a transfer never checked
    before this correction) refuse with zero binding-revision, event or
    transfer-receipt writes; a TERMINAL binding's stale claim and the
    DESTINATION issue's OWN live lease (its lane IS the checkout the
    destination legitimately receives) do not refuse. The holders that
    can no longer be created through the corrected production entries
    (a second live binding, another issue's lease over a bound
    identity) are seeded as pre-correction rows."""

    identity = text_worktree_identity("/tmp/matrix-lane")
    seed_binding(
        database,
        node="roadmap:matrix-src",
        issue="INFRA-1500",
        claims=[identity],
        state="in_development",
    )
    seed_binding(database, node="roadmap:matrix-dst", issue="INFRA-1501", claims=[])
    if holder in ("reserved_packet", "returned_packet"):
        seed_issue(database, "INFRA-1502", state="in_development")
        seed_packet(
            database,
            "packet-matrix",
            issue_id="INFRA-1502",
            state=holder.split("_")[0],
            worktree="/tmp/matrix-lane",
        )
    elif holder == "live_binding":
        seed_binding(
            database, node="roadmap:matrix-third", issue="INFRA-1503", claims=[]
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE work_node_bindings SET claims_json=? WHERE node_id=?",
                (json.dumps([identity]), "roadmap:matrix-third"),
            )
    elif holder == "terminal_binding":
        _seed_terminal_holder_row(
            database, node="roadmap:matrix-done", issue="INFRA-1504", claims=[]
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE work_node_bindings SET claims_json=? WHERE node_id=?",
                (json.dumps([identity]), "roadmap:matrix-done"),
            )
    elif holder == "same_issue_lease":
        seed_lease(
            database,
            issue_id="INFRA-1501",
            path="/tmp/matrix-lane",
            state="active",
            worktree_identity=identity,
        )
    elif holder == "other_issue_lease":
        seed_issue(database, "INFRA-1505", state="in_development")
        seed_lease(
            database,
            issue_id="INFRA-1505",
            path="/tmp/matrix-lane-alias",
            state="active",
            worktree_identity=identity,
        )

    events_before = _event_count(database)
    source_before = binding_row(database, "roadmap:matrix-src")
    destination_before = binding_row(database, "roadmap:matrix-dst")

    if expected_reason is None:
        receipt = _transfer(
            database,
            source="roadmap:matrix-src",
            destination="roadmap:matrix-dst",
            resources=[identity],
            owner="issue:INFRA-1500",
        )
        assert receipt.replayed is False
        assert held_claims(database, "roadmap:matrix-src") == []
        assert held_claims(database, "roadmap:matrix-dst") == [identity]
        assert _event_count(database) == events_before + 1
        return

    with pytest.raises(ResourceTransferRefused) as excinfo:
        _transfer(
            database,
            source="roadmap:matrix-src",
            destination="roadmap:matrix-dst",
            resources=[identity],
            owner="issue:INFRA-1500",
        )
    assert excinfo.value.reason == expected_reason
    assert identity in excinfo.value.detail
    assert binding_row(database, "roadmap:matrix-src") == source_before
    assert binding_row(database, "roadmap:matrix-dst") == destination_before
    assert _event_count(database) == events_before
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = ?",
            ("work_graph.resources_transferred",),
        ).fetchone()[0]
        == 0
    )


def test_transfer_refuses_over_the_source_issues_own_live_lease_from_a_real_checkout(
    database, tmp_path
):
    """Packet 2 through the PRODUCTION lease writer: the source issue's
    lane is leased through ``WorktreeLeases.register`` at a symlink alias
    of a real checkout (allowed -- the registering issue's OWN binding
    holds that identity), the alias is unlinked, and a transfer of the
    typed identity to ANOTHER issue's binding refuses
    ``worktree_held_by_lease`` with zero writes: that lease is live and
    belongs to an issue other than the destination. Reclaiming the lease
    lets the identical transfer commit exactly once; an exact replay
    returns the same receipt with no further event."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "own-lease-lane", "feature/own-lease")
    alias = tmp_path / "own-lease-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    identity = compute_git_worktree_identity(str(lane))

    seed_binding(
        database,
        node="roadmap:own-lease-src",
        issue="INFRA-1510",
        claims=[identity],
        state="in_development",
    )
    seed_binding(database, node="roadmap:own-lease-dst", issue="INFRA-1511", claims=[])
    lease = _production_leases(database).register(
        _lease_request(issue_id="INFRA-1510", repo=repo, path=alias)
    )
    assert lease.worktree_identity == identity
    alias.unlink()

    events_before = _event_count(database)
    with pytest.raises(ResourceTransferRefused) as excinfo:
        _transfer(
            database,
            source="roadmap:own-lease-src",
            destination="roadmap:own-lease-dst",
            resources=[identity],
            owner="issue:INFRA-1510",
        )
    assert excinfo.value.reason == "worktree_held_by_lease"
    assert lease.lease_id in excinfo.value.detail
    assert binding_row(database, "roadmap:own-lease-src")["revision"] == 1
    assert binding_row(database, "roadmap:own-lease-dst")["revision"] == 1
    assert _event_count(database) == events_before

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state='reclaimed' WHERE lease_id=?",
            (lease.lease_id,),
        )
    receipt = _transfer(
        database,
        source="roadmap:own-lease-src",
        destination="roadmap:own-lease-dst",
        resources=[identity],
        owner="issue:INFRA-1510",
    )
    assert receipt.replayed is False
    assert held_claims(database, "roadmap:own-lease-dst") == [identity]
    assert _event_count(database) == events_before + 1
    replayed = _transfer(
        database,
        source="roadmap:own-lease-src",
        destination="roadmap:own-lease-dst",
        resources=[identity],
        owner="issue:INFRA-1510",
    )
    assert replayed.replayed is True
    assert replayed.transfer_id == receipt.transfer_id
    assert _event_count(database) == events_before + 1


def _seed_transfer_vs_lease_shape(database, tmp_path):
    """The correction's own reproduction shape: the source issue's
    binding holds a real checkout's identity; that issue registers its
    lane lease at one alias while the identity is transferred to another
    issue's binding. Returns ``(repo, lane, alias, identity)``."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "race-lease-lane", "feature/race-lease")
    alias = tmp_path / "race-lease-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    identity = compute_git_worktree_identity(str(lane))
    seed_binding(
        database,
        node="roadmap:race-lease-src",
        issue="INFRA-1520",
        claims=[identity],
        state="in_development",
    )
    seed_binding(database, node="roadmap:race-lease-dst", issue="INFRA-1521", claims=[])
    return repo, lane, alias, identity


def _attempt_transfer_vs_lease(handle, *, repo, alias, identity):
    """Run both competing operations on ``handle`` in the order the
    caller's ordering fixes; each returns its outcome name."""

    def transfer():
        try:
            receipt = _transfer(
                handle,
                source="roadmap:race-lease-src",
                destination="roadmap:race-lease-dst",
                resources=[identity],
                owner="issue:INFRA-1520",
            )
        except ResourceTransferRefused as error:
            return ("refused", error.reason)
        return ("transferred", receipt.transfer_id)

    def register():
        try:
            lease = _production_leases(handle).register(
                _lease_request(issue_id="INFRA-1520", repo=repo, path=alias)
            )
        except ValueError as error:
            return ("refused", getattr(error, "code", str(error)))
        return ("registered", lease.lease_id)

    return transfer, register


@pytest.mark.parametrize("winner", ["lease", "transfer"])
def test_two_connections_transfer_vs_lease_registration_exactly_one_commits(
    database, tmp_path, winner
):
    """Packet 2, required test 1, BOTH orderings on two real database
    connections through distinct aliases of ONE physical checkout: the
    operation that reaches the writer lock first commits; the other
    observes its committed row and refuses typed -- ``worktree_held_by_
    lease`` for the transfer, ``worktree_held_by_binding`` for the lease
    -- with zero lease, binding-revision, event or transfer-receipt
    writes. Before this correction BOTH committed and the destination
    binding and the other issue's active lease held one ``wt:phys``
    identity together. Required test 3: replaying the winner afterwards
    is a zero-write no-op (same receipt / already-leased refusal)."""

    repo, _lane, alias, identity = _seed_transfer_vs_lease_shape(database, tmp_path)
    first = Database.open(Path(database.path))
    second = Database.open(Path(database.path))
    try:
        transfer_on_first, _ = _attempt_transfer_vs_lease(
            first, repo=repo, alias=alias, identity=identity
        )
        _, register_on_second = _attempt_transfer_vs_lease(
            second, repo=repo, alias=alias, identity=identity
        )
        events_before = _event_count(database)
        if winner == "lease":
            assert register_on_second()[0] == "registered"
            events_after_win = _event_count(database)
            assert events_after_win == events_before + 1
            outcome = transfer_on_first()
            assert outcome == ("refused", "worktree_held_by_lease")
            assert held_claims(database, "roadmap:race-lease-src") == [identity]
            assert held_claims(database, "roadmap:race-lease-dst") == []
            assert binding_row(database, "roadmap:race-lease-src")["revision"] == 1
            assert binding_row(database, "roadmap:race-lease-dst")["revision"] == 1
            assert _event_count(database) == events_after_win
            assert _event_count(database, "work_graph.resources_transferred") == 0
            # Replay of the winner: the identical lease is already
            # leased -- the established refusal, zero writes.
            with pytest.raises(ValueError, match="already leased"):
                _production_leases(database).register(
                    _lease_request(issue_id="INFRA-1520", repo=repo, path=alias)
                )
            assert len(_lease_rows(database, "INFRA-1520")) == 1
            assert _event_count(database) == events_after_win
        else:
            state, transfer_id = transfer_on_first()
            assert state == "transferred"
            events_after_win = _event_count(database)
            assert events_after_win == events_before + 1
            outcome = register_on_second()
            assert outcome == ("refused", "worktree_held_by_binding")
            assert _lease_rows(database, "INFRA-1520") == []
            assert held_claims(database, "roadmap:race-lease-dst") == [identity]
            assert binding_row(database, "roadmap:race-lease-src")["revision"] == 2
            assert binding_row(database, "roadmap:race-lease-dst")["revision"] == 2
            assert _event_count(database) == events_after_win
            assert _event_count(database, "worktree.registered") == 0
            # Replay of the winner: the identical transfer identity
            # returns the original receipt, no second event.
            replayed = _transfer(
                database,
                source="roadmap:race-lease-src",
                destination="roadmap:race-lease-dst",
                resources=[identity],
                owner="issue:INFRA-1520",
            )
            assert replayed.replayed is True
            assert replayed.transfer_id == transfer_id
            assert _event_count(database) == events_after_win
    finally:
        first.close()
        second.close()


def test_two_threads_race_transfer_against_lease_registration(database, tmp_path):
    """Packet 2 under genuine concurrent contention: two threads, two
    connections, the same physical checkout through distinct aliases.
    Whatever the interleaving, exactly one operation commits, the loser
    reports its typed reason, and the durable state matches the winner
    alone."""

    repo, _lane, alias, identity = _seed_transfer_vs_lease_shape(database, tmp_path)
    results: dict[str, tuple[str, str]] = {}
    lock = threading.Lock()

    def run(name: str) -> None:
        handle = Database.open(Path(database.path))
        try:
            transfer, register = _attempt_transfer_vs_lease(
                handle, repo=repo, alias=alias, identity=identity
            )
            outcome = transfer() if name == "transfer" else register()
        finally:
            handle.close()
        with lock:
            results[name] = outcome

    threads = [
        threading.Thread(target=run, args=("transfer",)),
        threading.Thread(target=run, args=("lease",)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    winners = [name for name, (state, _) in results.items() if state != "refused"]
    assert len(winners) == 1, results
    if winners == ["transfer"]:
        assert results["lease"] == ("refused", "worktree_held_by_binding")
        assert _lease_rows(database, "INFRA-1520") == []
        assert held_claims(database, "roadmap:race-lease-dst") == [identity]
        assert _event_count(database, "worktree.registered") == 0
    else:
        assert results["transfer"] == ("refused", "worktree_held_by_lease")
        assert len(_lease_rows(database, "INFRA-1520")) == 1
        assert held_claims(database, "roadmap:race-lease-dst") == []
        assert _event_count(database, "work_graph.resources_transferred") == 0


def test_lease_registration_replays_exactly_once_after_a_crash_boundary(
    database, tmp_path
):
    """Packet 2, required test 3 (lease side): a crash between the
    lease INSERT and its ``worktree.registered`` event rolls the whole
    registration back -- the holder check having already passed -- and
    the retry commits exactly one lease row and one event; once
    committed, the identity it holds refuses a competing transfer, and
    a second registration is the established already-leased refusal."""

    repo, _lane, alias, identity = _seed_transfer_vs_lease_shape(database, tmp_path)
    crashing_events = EventStore(database)
    crashing_events.append = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        RuntimeError("simulated crash after lease insert")
    )
    crashing = WorktreeLeases(
        database,
        crashing_events,
        now=lambda: NOW,
        worktree_identity=compute_git_worktree_identity,
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        crashing.register(_lease_request(issue_id="INFRA-1520", repo=repo, path=alias))
    assert _lease_rows(database, "INFRA-1520") == []
    assert _event_count(database, "worktree.registered") == 0

    lease = _production_leases(database).register(
        _lease_request(issue_id="INFRA-1520", repo=repo, path=alias)
    )
    assert lease.worktree_identity == identity
    assert len(_lease_rows(database, "INFRA-1520")) == 1
    assert _event_count(database, "worktree.registered") == 1
    with pytest.raises(ValueError, match="already leased"):
        _production_leases(database).register(
            _lease_request(issue_id="INFRA-1520", repo=repo, path=alias)
        )
    assert len(_lease_rows(database, "INFRA-1520")) == 1
    assert _event_count(database, "worktree.registered") == 1
    with pytest.raises(ResourceTransferRefused) as excinfo:
        _transfer(
            database,
            source="roadmap:race-lease-src",
            destination="roadmap:race-lease-dst",
            resources=[identity],
            owner="issue:INFRA-1520",
        )
    assert excinfo.value.reason == "worktree_held_by_lease"


# -- packet 4: initial bind applies the same authority as renewal --------------


def _first_bind(database, *, node: str, issue: str):
    return bind_node(
        database,
        node_id=node,
        execution_node=f"issue:{issue}",
        completion={"kind": "manual"},
        expected_revision=0,
        now=NOW,
    )


def _declare_node(database, *, node: str, issue: str, claims: list[str]) -> None:
    if (
        database.execute(
            "SELECT 1 FROM admitted_issues WHERE issue_id=?", (issue,)
        ).fetchone()
        is None
    ):
        seed_issue(database, issue, state="in_development")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id=node, project_key=PROJECT, title=issue, issue_id=issue, claims=claims
    )


def _assert_first_bind_refused(database, *, node, issue, resources, holder_kind):
    events_before = _event_count(database)
    bindings_before = database.execute(
        "SELECT node_id, revision, claims_json FROM work_node_bindings "
        "ORDER BY node_id"
    ).fetchall()
    with pytest.raises(BindingClaimOverlap) as excinfo:
        _first_bind(database, node=node, issue=issue)
    assert excinfo.value.reason == "claim_overlap_with_other_binding"
    assert excinfo.value.resources == tuple(sorted(resources))
    assert {holder.kind for holder in excinfo.value.holders} == {holder_kind}
    assert (
        database.execute(
            "SELECT COUNT(*) FROM work_node_bindings WHERE node_id=?", (node,)
        ).fetchone()[0]
        == 0
    )
    assert _event_count(database) == events_before
    assert (
        database.execute(
            "SELECT node_id, revision, claims_json FROM work_node_bindings "
            "ORDER BY node_id"
        ).fetchall()
        == bindings_before
    )
    return excinfo.value


def test_first_bind_refuses_over_a_live_bindings_shared_resource_and_worktree(
    database,
):
    """Packet 4, required test 1 (service level; the CLI proof is in
    tests/test_cli.py): the correction's own reproduction -- an
    in-development holder binding for ``resource:shared`` plus a
    physical worktree identity, then a FIRST bind (expected revision 0)
    of another in-development issue declaring the same claims. Before
    this correction both rows committed at revision 1; now the first
    bind refuses ``BindingClaimOverlap`` naming the binding holder, with
    zero writes (no binding row, no event, the holder's revision and
    claims untouched). Each exclusive claim alone refuses too."""

    identity = text_worktree_identity("/tmp/first-bind-lane")
    seed_binding(
        database,
        node="roadmap:first-holder",
        issue="INFRA-1600",
        claims=["resource:shared", identity, "file:src/shared.py"],
        state="in_development",
    )
    _declare_node(
        database,
        node="roadmap:first-taker",
        issue="INFRA-1601",
        claims=["resource:shared", identity, "file:src/shared.py"],
    )
    refusal = _assert_first_bind_refused(
        database,
        node="roadmap:first-taker",
        issue="INFRA-1601",
        resources=["resource:shared", identity],
        holder_kind="binding",
    )
    assert [holder.holder_id for holder in refusal.holders] == ["roadmap:first-holder"]
    assert refusal.holders[0].issue_id == "INFRA-1600"
    assert set(refusal.holders[0].claims) == {"resource:shared", identity}
    assert binding_row(database, "roadmap:first-holder")["revision"] == 1

    _declare_node(
        database,
        node="roadmap:first-resource-only",
        issue="INFRA-1602",
        claims=["resource:shared"],
    )
    _assert_first_bind_refused(
        database,
        node="roadmap:first-resource-only",
        issue="INFRA-1602",
        resources=["resource:shared"],
        holder_kind="binding",
    )
    _declare_node(
        database,
        node="roadmap:first-worktree-only",
        issue="INFRA-1603",
        claims=[identity],
    )
    _assert_first_bind_refused(
        database,
        node="roadmap:first-worktree-only",
        issue="INFRA-1603",
        resources=[identity],
        holder_kind="binding",
    )


@pytest.mark.parametrize("holder", ["lease", "reserved_packet", "returned_packet"])
def test_first_bind_refuses_over_another_issues_lease_and_claim_holding_packets(
    database, holder
):
    """Packet 4, required test 2: a first bind over another issue's
    live lease, or over a reserved/returned packet's worktree, refuses
    typed with zero writes -- the same holder classes a renewal already
    refused, now applied at expected revision 0. A settled packet or a
    reclaimed lease frees the claim and the identical first bind then
    commits at revision 1."""

    identity = text_worktree_identity("/tmp/first-holder-lane")
    seed_issue(database, "INFRA-1610", state="in_development")
    if holder == "lease":
        seed_lease(
            database,
            issue_id="INFRA-1610",
            path="/tmp/first-holder-lane",
            state="active",
            worktree_identity=identity,
        )
    else:
        seed_packet(
            database,
            "packet-first-holder",
            issue_id="INFRA-1610",
            state=holder.split("_")[0],
            worktree="/tmp/first-holder-lane",
        )
    _declare_node(
        database,
        node="roadmap:first-over-holder",
        issue="INFRA-1611",
        claims=[identity],
    )
    refusal = _assert_first_bind_refused(
        database,
        node="roadmap:first-over-holder",
        issue="INFRA-1611",
        resources=[identity],
        holder_kind="lease" if holder == "lease" else "packet",
    )
    assert refusal.holders[0].issue_id == "INFRA-1610"

    with database.transaction() as connection:
        if holder == "lease":
            connection.execute(
                "UPDATE worktree_leases SET state='reclaimed' WHERE issue_id=?",
                ("INFRA-1610",),
            )
        else:
            connection.execute(
                "UPDATE subagent_packets SET state='accepted' WHERE packet_id=?",
                ("packet-first-holder",),
            )
    bound = _first_bind(database, node="roadmap:first-over-holder", issue="INFRA-1611")
    assert bound["revision"] == 1
    assert held_claims(database, "roadmap:first-over-holder") == [identity]


def test_two_connections_race_first_bind_against_packet_reservation(
    database, tmp_path
):
    """Packet 4, required test 2 (race): a FIRST bind at expected
    revision 0 races a packet reservation for the identical physical
    checkout (through a since-unlinked alias) on two real connections.
    Exactly one commits; the loser leaves nothing. The binding's issue
    has NO existing binding, so this is the initial-bind path the
    correction opens to the authority -- the previous race test could
    only protect a renewal by seeding an existing binding first."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "race-first-lane", "feature/race-first")
    alias = tmp_path / "race-first-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    identity = compute_git_worktree_identity(str(lane))

    _declare_node(
        database, node="roadmap:race-first", issue="INFRA-1620", claims=[identity]
    )
    seed_issue(database, "INFRA-1621", state="in_development")
    seed_packet(
        database,
        "packet-race-first",
        issue_id="INFRA-1621",
        state="planned",
        allowed_files=["race.py"],
        worktree=str(alias),
        worktree_identity=compute_git_worktree_identity(str(alias)),
    )
    alias.unlink()

    results: dict[str, str] = {}
    lock = threading.Lock()

    def run_bind() -> None:
        handle = Database.open(Path(database.path))
        try:
            try:
                _first_bind(handle, node="roadmap:race-first", issue="INFRA-1620")
                outcome = "bound"
            except BindingClaimOverlap as error:
                outcome = f"refused:{error.holders[0].kind}"
        finally:
            handle.close()
        with lock:
            results["bind"] = outcome

    def run_reserve() -> None:
        handle = Database.open(Path(database.path))
        try:
            packets = SubagentPackets(
                handle, events=EventStore(handle), now=lambda: NOW
            )
            try:
                packets.reserve(
                    "packet-race-first",
                    session_id="session-1",
                    tool_use_id="tool-use-race-first",
                    guard=lambda connection: reservation_guard_in(
                        connection,
                        project_key=PROJECT,
                        issue_id="INFRA-1621",
                        packet_id="packet-race-first",
                        now=NOW,
                    ),
                )
                outcome = "reserved"
            except PacketRefused:
                outcome = "refused"
        finally:
            handle.close()
        with lock:
            results["reserve"] = outcome

    threads = [threading.Thread(target=run_bind), threading.Thread(target=run_reserve)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    succeeded = [
        name for name, outcome in results.items() if not outcome.startswith("refused")
    ]
    assert len(succeeded) == 1, results
    packet_state = database.execute(
        "SELECT state FROM subagent_packets WHERE packet_id=?", ("packet-race-first",)
    ).fetchone()[0]
    if results["bind"] == "bound":
        assert held_claims(database, "roadmap:race-first") == [identity]
        assert packet_state == "planned"
        # Exact replay of the winning first bind: the identical
        # established binding is returned untouched, no revision bump.
        replayed = _first_bind(database, node="roadmap:race-first", issue="INFRA-1620")
        assert replayed["revision"] == 1
    else:
        assert results["bind"] == "refused:packet"
        assert (
            database.execute(
                "SELECT COUNT(*) FROM work_node_bindings WHERE node_id=?",
                ("roadmap:race-first",),
            ).fetchone()[0]
            == 0
        )
        assert packet_state == "reserved"


def test_two_connections_race_first_bind_against_lease_registration(
    database, tmp_path
):
    """Packet 4, required test 2 (race, lease side): a FIRST bind of
    one issue declaring a real checkout's identity races ANOTHER
    issue's production lease registration at an alias of that checkout.
    Exactly one commits: a committed lease refuses the bind (holder
    ``lease``), a committed binding refuses the lease
    (``worktree_held_by_binding``)."""

    repo = tmp_path / "repo"
    _init_repo(repo)
    lane = _linked_worktree(repo, tmp_path / "race-bl-lane", "feature/race-bl")
    alias = tmp_path / "race-bl-lane-link"
    alias.symlink_to(lane, target_is_directory=True)
    identity = compute_git_worktree_identity(str(lane))
    _declare_node(
        database, node="roadmap:race-bl", issue="INFRA-1630", claims=[identity]
    )
    seed_issue(database, "INFRA-1631", state="in_development")

    results: dict[str, str] = {}
    lock = threading.Lock()

    def run_bind() -> None:
        handle = Database.open(Path(database.path))
        try:
            try:
                _first_bind(handle, node="roadmap:race-bl", issue="INFRA-1630")
                outcome = "bound"
            except BindingClaimOverlap as error:
                outcome = f"refused:{error.holders[0].kind}"
        finally:
            handle.close()
        with lock:
            results["bind"] = outcome

    def run_register() -> None:
        handle = Database.open(Path(database.path))
        try:
            try:
                _production_leases(handle).register(
                    _lease_request(issue_id="INFRA-1631", repo=repo, path=alias)
                )
                outcome = "registered"
            except ValueError as error:
                outcome = f"refused:{getattr(error, 'code', '')}"
        finally:
            handle.close()
        with lock:
            results["lease"] = outcome

    threads = [threading.Thread(target=run_bind), threading.Thread(target=run_register)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    succeeded = [
        name for name, outcome in results.items() if not outcome.startswith("refused")
    ]
    assert len(succeeded) == 1, results
    if results["bind"] == "bound":
        assert results["lease"] == "refused:worktree_held_by_binding"
        assert _lease_rows(database, "INFRA-1631") == []
        assert held_claims(database, "roadmap:race-bl") == [identity]
    else:
        assert results["bind"] == "refused:lease"
        assert len(_lease_rows(database, "INFRA-1631")) == 1
        assert (
            database.execute(
                "SELECT COUNT(*) FROM work_node_bindings WHERE node_id=?",
                ("roadmap:race-bl",),
            ).fetchone()[0]
            == 0
        )


def test_first_bind_with_overlapping_file_scope_in_a_distinct_worktree_succeeds(
    database,
):
    """Packet 4, required test 3 (success): file scope is shareable --
    two issues, each in its own isolated worktree, declaring the same
    ``file:`` claims both first-bind at revision 1; only an exclusive
    kind refuses."""

    lane_a = text_worktree_identity("/tmp/file-scope-a")
    lane_b = text_worktree_identity("/tmp/file-scope-b")
    seed_binding(
        database,
        node="roadmap:file-a",
        issue="INFRA-1640",
        claims=[lane_a, "file:src/shared.py", "file:src/other.py"],
        state="in_development",
    )
    _declare_node(
        database,
        node="roadmap:file-b",
        issue="INFRA-1641",
        claims=[lane_b, "file:src/shared.py"],
    )
    bound = _first_bind(database, node="roadmap:file-b", issue="INFRA-1641")
    assert bound["revision"] == 1
    assert held_claims(database, "roadmap:file-b") == sorted(
        [lane_b, "file:src/shared.py"]
    )
    assert binding_row(database, "roadmap:file-a")["revision"] == 1


def test_first_bind_releases_a_terminal_holders_claim_once_and_replays_exactly(
    database,
):
    """Packet 4, required test 3 (terminal release and replay): a
    TERMINAL holder (its issue ``done``) still lists the shared resource
    and worktree in its ``claims_json``; a FIRST bind of a new issue
    reusing them now runs the same terminal-holder release decision a
    renewal does -- the terminal binding durably loses exactly the
    reused claims, its revision bumps once, ONE ``claims_released``
    event is journaled -- and an exact replay of the first bind returns
    the identical established binding with no further revision, event
    or holder change."""

    identity = text_worktree_identity("/tmp/terminal-lane")
    _seed_terminal_holder_row(
        database,
        node="roadmap:term-holder",
        issue="INFRA-1650",
        claims=["resource:shared", identity, "file:src/keep.py"],
    )
    _declare_node(
        database,
        node="roadmap:term-taker",
        issue="INFRA-1651",
        claims=["resource:shared", identity],
    )
    events_before = _event_count(database)
    bound = _first_bind(database, node="roadmap:term-taker", issue="INFRA-1651")
    assert bound["revision"] == 1
    assert held_claims(database, "roadmap:term-taker") == sorted(
        ["resource:shared", identity]
    )
    holder = binding_row(database, "roadmap:term-holder")
    assert holder["revision"] == 2
    assert json.loads(holder["claims_json"]) == ["file:src/keep.py"]
    assert _event_count(database, "work_graph.binding.claims_released") == 1
    assert _event_count(database, "work_graph.binding_changed") >= 1
    events_after = _event_count(database)
    assert events_after == events_before + 2

    replayed = _first_bind(database, node="roadmap:term-taker", issue="INFRA-1651")
    assert replayed == bound
    assert binding_row(database, "roadmap:term-holder") == holder
    assert _event_count(database) == events_after
    assert _event_count(database, "work_graph.binding.claims_released") == 1

    # The released resource is now singly owned: another first bind of
    # a further issue refuses against the NEW live owner, never against
    # the historical holder.
    _declare_node(
        database,
        node="roadmap:term-third",
        issue="INFRA-1652",
        claims=["resource:shared"],
    )
    refusal = _assert_first_bind_refused(
        database,
        node="roadmap:term-third",
        issue="INFRA-1652",
        resources=["resource:shared"],
        holder_kind="binding",
    )
    assert [holder.holder_id for holder in refusal.holders] == ["roadmap:term-taker"]
