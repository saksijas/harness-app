"""Verification results as executable graph evidence (INFRA-339).

A roadmap verification node completes ONLY on the exact
``verification_receipts`` row it is bound to -- matching the WHOLE
attested tuple (gate_id, command, tree_hash, candidate_sha,
dirty_patch_hash, dependency_hash, runner_fingerprint), exit code 0, AND
passing signature attestation through ``Verifier.validate_attested``
(INFRA-339 packet 3) -- never on an issue merging, never on a receipt for
another gate, another tree, a different candidate commit (Sol correction
03f54358: two different candidate SHAs can share one identical tree, e.g.
an empty commit, so ``candidate_sha`` -- ``git rev-parse HEAD``,
runner-measured -- is required in the exact match), a different
dirty/dependency/runner/command identity, or an unattestable (forged)
row ("stale result for another SHA"). That completion is committed in
the SAME transaction
:meth:`hermes_orchestrator.verifier.Verifier.run_verified` uses to
record the receipt and its ``verification_receipt.recorded`` event, so
the node's successors release atomically with the receipt rather than
waiting on a later, separate repair tick. An identical rerun mints no
second receipt row and no second recorded event (INFRA-339 packet 4).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_lifecycle import (
    LEGACY_VERIFICATION_REASON,
    bind_node,
    drift_report,
    scope_hash,
    tick,
)
from hermes_orchestrator.graph_lifecycle import reconcile_in as _reconcile_in
from hermes_orchestrator.project_work_graph import WorkGraphStore, build_graph
from hermes_orchestrator.verifier import Verifier
from tests.test_db import _apply_through
from tests.test_graph_lifecycle import NOW, PROJECT, database  # noqa: F401
from tests.test_project_work_graph import seed_issue
from tests.test_verifier import git, repo  # noqa: F401

PASS_COMMAND = "python3 -c \"print('1 passed')\""
FAIL_COMMAND = 'python3 -c "import sys; sys.exit(1)"'


def _tree_hash(checkout: Path) -> str:
    """The exact tree hash ``Verifier._context`` would measure for
    ``checkout`` right now -- computed independently here so a test can
    assert it changed (or bind a node to it) around a commit."""

    completed = subprocess.run(
        ("git", "-C", str(checkout), "rev-parse", "HEAD^{tree}"),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _head_sha(checkout: Path) -> str:
    """The exact candidate commit ``Verifier._context`` would measure for
    ``checkout`` right now (INFRA-339 packet 3) -- computed independently
    here so a test can assert it changed (or bind a node to it) across an
    empty commit that leaves the tree untouched."""

    completed = subprocess.run(
        ("git", "-C", str(checkout), "rev-parse", "HEAD"),
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def _state(db, node_id: str) -> str:
    return str(
        db.execute(
            "SELECT state FROM work_nodes WHERE node_id=?", (node_id,)
        ).fetchone()[0]
    )


@pytest.fixture
def verifier(database, tmp_path: Path) -> Verifier:  # noqa: F811
    return Verifier(
        database,
        events=EventStore(database),
        state_dir=tmp_path / "state",
        now=lambda: NOW,
    )


def _verification_completion(context: dict) -> dict:
    """The full INFRA-339 packet 3 ``verification_receipt`` policy for the
    EXACT tested identity ``context`` describes -- ``context`` is normally
    ``Verifier._context(cwd, gate_id, command)``'s own return value, so a
    test can bind a node to the precise evidence it is about to produce
    (or has already produced) before that receipt necessarily exists."""

    assert set(context) == {
        "gate_id",
        "command",
        "tree_hash",
        "candidate_sha",
        "dirty_patch_hash",
        "dependency_hash",
        "runner_fingerprint",
    }
    return {"kind": "verification_receipt", **context}


def _bind_verification(db, *, node_id: str, completion: dict):
    return bind_node(
        db,
        node_id=node_id,
        execution_node=f"verification:{completion['gate_id']}",
        completion=completion,
        expected_revision=0,
        now=NOW,
    )


# --- 1. bind_node_in policy shape validation ---------------------------


FULL_VERIFICATION_COMPLETION = {
    "kind": "verification_receipt",
    "gate_id": "gate-1",
    "tree_hash": "a" * 40,
    "candidate_sha": "c" * 40,
    "dirty_patch_hash": "",
    "dependency_hash": "b" * 64,
    "runner_fingerprint": "runner-fp",
    "command": "pytest -q",
}


def test_bind_node_in_validates_verification_receipt_shape(database):  # noqa: F811
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")

    binding = _bind_verification(
        database, node_id="roadmap:verify", completion=FULL_VERIFICATION_COMPLETION
    )
    assert binding["execution_node"] == "verification:gate-1"
    assert json.loads(binding["completion_json"]) == FULL_VERIFICATION_COMPLETION

    store.upsert_node(node_id="roadmap:verify2", project_key=PROJECT, title="Gate2")

    def _rebind(completion: dict) -> None:
        bind_node(
            database,
            node_id="roadmap:verify2",
            execution_node="verification:gate-2",
            completion=completion,
            expected_revision=0,
            now=NOW,
        )

    base = {**FULL_VERIFICATION_COMPLETION, "gate_id": "gate-2"}

    missing = dict(base)
    del missing["dependency_hash"]
    with pytest.raises(
        ValueError,
        match="exactly kind, gate_id, tree_hash, candidate_sha, "
        "dirty_patch_hash, dependency_hash, runner_fingerprint and command",
    ):
        _rebind(missing)
    with pytest.raises(ValueError, match="exactly kind, gate_id, tree_hash"):
        _rebind({**base, "extra": "nope"})
    with pytest.raises(ValueError, match="40-hex git tree_hash"):
        _rebind({**base, "tree_hash": "not-hex"})
    with pytest.raises(ValueError, match="40-hex git candidate_sha"):
        _rebind({**base, "candidate_sha": "not-hex"})
    with pytest.raises(ValueError, match="non-empty gate_id"):
        _rebind({**base, "gate_id": ""})
    with pytest.raises(ValueError, match="dependency_hash"):
        _rebind({**base, "dependency_hash": "not-hex"})
    with pytest.raises(ValueError, match="dirty_patch_hash"):
        _rebind({**base, "dirty_patch_hash": "not-hex-and-not-empty"})
    with pytest.raises(ValueError, match="non-empty runner_fingerprint"):
        _rebind({**base, "runner_fingerprint": ""})
    with pytest.raises(ValueError, match="non-empty command"):
        _rebind({**base, "command": ""})
    # The executor must exactly name the policy's own gate_id.
    with pytest.raises(ValueError, match="non-dispatching executor"):
        bind_node(
            database,
            node_id="roadmap:verify2",
            execution_node="verification:wrong-gate",
            completion=base,
            expected_revision=0,
            now=NOW,
        )


def test_bind_node_in_refuses_an_unauthorized_command_for_an_authorized_gate(
    database,  # noqa: F811
    monkeypatch,
):
    monkeypatch.setattr(
        "hermes_orchestrator.verifier.AUTHORIZED_GATES",
        {"authorized-gate": "uv run pytest -q"},
    )
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")

    with pytest.raises(ValueError, match="authorized only for the command"):
        bind_node(
            database,
            node_id="roadmap:verify",
            execution_node="verification:authorized-gate",
            completion={
                **FULL_VERIFICATION_COMPLETION,
                "gate_id": "authorized-gate",
                "command": "pytest -k smoke",
            },
            expected_revision=0,
            now=NOW,
        )
    # And an equivalent-but-differently-quoted authorized command is
    # accepted, stored NORMALIZED (INFRA-339 packet 3).
    binding = bind_node(
        database,
        node_id="roadmap:verify",
        execution_node="verification:authorized-gate",
        completion={
            **FULL_VERIFICATION_COMPLETION,
            "gate_id": "authorized-gate",
            "command": "uv   run   pytest   -q",
        },
        expected_revision=0,
        now=NOW,
    )
    assert json.loads(binding["completion_json"])["command"] == "uv run pytest -q"


# --- 2. Blocked prerequisite: evidence completes; readiness follows graph --


def test_blocked_prerequisite_completes_via_evidence_but_readiness_follows_graph(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:prereq", project_key=PROJECT, title="Prereq")
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    store.upsert_edge(
        from_node="roadmap:prereq", to_node="roadmap:verify", project_key=PROJECT
    )

    gate_id = "gate-blocked"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    graph_before = build_graph(database, PROJECT, now=NOW)
    before = next(n for n in graph_before.nodes if n.node_id == "roadmap:verify")
    assert before.state == "planned"
    assert not before.dependency_ready
    assert "roadmap:verify" not in graph_before.ready

    receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert receipt.exit_code == 0
    assert _state(database, "roadmap:verify") == "done"

    graph_after = build_graph(database, PROJECT, now=NOW)
    after = next(n for n in graph_after.nodes if n.node_id == "roadmap:verify")
    assert after.state == "done"
    # Evidence is evidence: the node completed even though its own
    # prerequisite never finished. dependency_ready stays the purely
    # structural, graph-derived fact it always was -- it is never
    # forced true by an unrelated completion.
    assert not after.dependency_ready
    assert "roadmap:verify" not in graph_after.ready


# --- 3. Dependency release, same transaction as the receipt ---------------


def test_dependency_release_same_transaction_as_receipt(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    store.upsert_node(node_id="roadmap:successor", project_key=PROJECT, title="Next")
    store.upsert_edge(
        from_node="roadmap:verify", to_node="roadmap:successor", project_key=PROJECT
    )

    gate_id = "gate-release"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    graph_before = build_graph(database, PROJECT, now=NOW)
    assert "roadmap:successor" not in graph_before.ready

    receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert receipt.exit_code == 0

    recorded = database.execute(
        "SELECT sequence FROM events WHERE event_type='verification_receipt.recorded' "
        "AND aggregate_id=?",
        (receipt.receipt_id,),
    ).fetchone()
    reconciled = database.execute(
        "SELECT sequence FROM events WHERE event_type='work_graph.reconciled' "
        "AND aggregate_id='roadmap:verify'"
    ).fetchone()
    assert recorded is not None
    assert reconciled is not None
    assert reconciled["sequence"] == recorded["sequence"] + 1

    assert _state(database, "roadmap:verify") == "done"

    graph_after = build_graph(database, PROJECT, now=NOW)
    assert "roadmap:successor" in graph_after.ready


# --- 4. Stale result never completes ---------------------------------------


def test_stale_results_never_complete_the_exact_binding(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-stale"
    bound_tree = _tree_hash(repo)
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    # A failing run at the EXACT bound gate/tree never completes it.
    failing = verifier.run_verified(repo, gate_id=gate_id, command=FAIL_COMMAND)
    assert failing.exit_code != 0
    assert _state(database, "roadmap:verify") == "planned"

    # A green run for a DIFFERENT gate at the same tree never completes it.
    verifier.run_verified(repo, gate_id="other-gate", command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "planned"

    # A green run for the SAME gate at a DIFFERENT (newer) tree never
    # completes a binding for the earlier tree.
    (repo / "README.md").write_text("changed\n")
    git(repo, "add", "README.md")
    git(repo, "commit", "-qm", "second")
    assert _tree_hash(repo) != bound_tree
    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "planned"

    reason = drift_report(database, project_key=PROJECT)[0]["reason"]
    assert "waiting" in reason


# --- 5. Honest causation -----------------------------------------------------


def test_honest_causation_names_the_exact_receipt_event(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-causation"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)

    recorded = database.execute(
        "SELECT sequence, event_id FROM events WHERE "
        "event_type='verification_receipt.recorded' AND aggregate_id=?",
        (receipt.receipt_id,),
    ).fetchone()
    reconciled = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.reconciled' "
        "AND aggregate_id='roadmap:verify'"
    ).fetchone()
    payload = json.loads(reconciled["payload_json"])

    assert payload["causation"] == "evidence"
    assert payload["evidence_sequence"] == recorded["sequence"]
    assert payload["evidence_event_id"] == recorded["event_id"]
    assert payload["trigger_sequence"] == recorded["sequence"]


# --- 6. Rollback -------------------------------------------------------------


def test_reconcile_failure_rolls_back_receipt_and_event_together(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
    monkeypatch,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-rollback"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    def boom(*args, **kwargs):
        raise RuntimeError("injected reconcile failure")

    with monkeypatch.context() as patched:
        patched.setattr("hermes_orchestrator.graph_lifecycle.reconcile_in", boom)
        with pytest.raises(RuntimeError, match="injected reconcile failure"):
            verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)

    assert (
        database.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type='verification_receipt.recorded'"
        ).fetchone()[0]
        == 0
    )
    assert _state(database, "roadmap:verify") == "planned"

    # A later, identical run (no injected failure) records both.
    receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert receipt.exit_code == 0
    assert (
        database.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0]
        == 1
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type='verification_receipt.recorded'"
        ).fetchone()[0]
        == 1
    )
    assert _state(database, "roadmap:verify") == "done"


# --- 7. Restart / replay ------------------------------------------------------


def test_identical_rerun_and_fresh_tick_add_nothing(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-replay"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    first = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "done"

    receipts_before = database.execute(
        "SELECT COUNT(*) FROM verification_receipts"
    ).fetchone()[0]
    recorded_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='verification_receipt.recorded'"
    ).fetchone()[0]
    reconciled_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
    ).fetchone()[0]
    watermark_before = database.execute(
        "SELECT event_watermark FROM work_graph_repair WHERE singleton=1"
    ).fetchone()[0]

    second = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert second.receipt_id == first.receipt_id
    assert (
        database.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0]
        == receipts_before
    )
    # INFRA-339 packet 4: a duplicate receipt mints no second recorded
    # event, so the durable repair watermark it would otherwise advance
    # stays exactly where it was.
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type='verification_receipt.recorded'"
        ).fetchone()[0]
        == recorded_before
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
        == reconciled_before
    )
    assert (
        database.execute(
            "SELECT event_watermark FROM work_graph_repair WHERE singleton=1"
        ).fetchone()[0]
        == watermark_before
    )
    assert _state(database, "roadmap:verify") == "done"

    # A fresh Database handle over the same file models a restart; a
    # tick over it reconciles nothing new -- the node is already done.
    path = database.execute("PRAGMA database_list").fetchone()[2]
    reopened = Database.open(Path(path))
    try:
        assert tick(reopened, now=NOW) == []
    finally:
        reopened.close()


# --- 8. Issue merge is not verification --------------------------------------


def test_review_merged_and_verification_receipt_are_independent(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    issue_id = "INFRA-9"
    seed_issue(database, issue_id, state="queued")
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(
        node_id="roadmap:issue-slice",
        project_key=PROJECT,
        title="Slice",
        issue_id=issue_id,
    )
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")

    database.execute(
        "INSERT INTO reviews (review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, created_at, "
        "updated_at) VALUES ('review-9', ?, ?, 'wake-9', 'repo', 'branch', 1, "
        "'sha-9', 'approved', ?, ?)",
        (PROJECT, issue_id, NOW.isoformat(), NOW.isoformat()),
    )
    bind_node(
        database,
        node_id="roadmap:issue-slice",
        execution_node=f"issue:{issue_id}",
        completion={
            "kind": "review_merged",
            "review_id": "review-9",
            "reviewed_sha": "sha-9",
        },
        expected_revision=0,
        now=NOW,
    )
    gate_id = "gate-independent"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    # Recording the verification receipt completes ONLY the
    # verification node -- the review_merged node is untouched.
    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "done"
    assert _state(database, "roadmap:issue-slice") == "planned"

    # Merging the review completes ONLY the review_merged node -- the
    # already-done verification node is untouched.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state='merged', merge_sha='merge-9' "
            "WHERE review_id='review-9'"
        )
        EventStore(database).append(
            connection,
            EventInput(
                event_type="review.merged",
                aggregate_type="review",
                aggregate_id="review-9",
                payload={},
            ),
        )
    tick(database, now=NOW)
    assert _state(database, "roadmap:issue-slice") == "done"
    assert _state(database, "roadmap:verify") == "done"


# --- 9. Packet 3: dirty tracked patch never completes the clean binding ------


def test_dirty_working_tree_run_never_completes_a_binding_for_the_clean_context(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    """Sol's evidenced defect: binding roadmap:verify to a clean HEAD
    tree, editing a TRACKED file without committing, and running the
    green gate produces a receipt with the SAME tree_hash plus a
    non-empty dirty_patch_hash -- under the old gate/tree-only policy
    this falsely completed the node. It must not."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-dirty"
    clean_context = verifier._context(repo, gate_id, PASS_COMMAND)
    assert clean_context["dirty_patch_hash"] == ""
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(clean_context),
    )

    # Modify a TRACKED file without committing: HEAD's tree_hash is
    # unchanged, but the working tree is no longer clean.
    (repo / "README.md").write_text("dirty but same HEAD tree\n")

    receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert receipt.exit_code == 0
    assert receipt.tree_hash == clean_context["tree_hash"]
    assert receipt.dirty_patch_hash != ""

    assert _state(database, "roadmap:verify") == "planned"
    reason = drift_report(database, project_key=PROJECT)[0]["reason"]
    assert reason == "waiting for exact verification receipt"


# --- 10. Packet 3: every other mismatched dimension refuses completion too --


@pytest.mark.parametrize(
    "field",
    ["dependency_hash", "runner_fingerprint", "command", "tree_hash", "candidate_sha"],
)
def test_mismatched_context_dimension_never_completes_the_binding(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
    field,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = f"gate-mismatch-{field}"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    completion = _verification_completion(context)
    wrong = dict(completion)
    if field == "command":
        wrong["command"] = "python3 -c \"print('a different command')\""
    elif field == "tree_hash":
        wrong["tree_hash"] = "f" * 40
    elif field == "candidate_sha":
        wrong["candidate_sha"] = "e" * 40
    elif field == "dependency_hash":
        wrong["dependency_hash"] = "c" * 64
    elif field == "runner_fingerprint":
        wrong["runner_fingerprint"] = "a-different-runner-fingerprint"
    _bind_verification(database, node_id="roadmap:verify", completion=wrong)

    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)

    assert _state(database, "roadmap:verify") == "planned"
    reason = drift_report(database, project_key=PROJECT)[0]["reason"]
    assert reason == "waiting for exact verification receipt"


# --- 11. Packet 3: a forged receipt row never completes the binding ---------


def test_forged_receipt_row_never_completes_the_binding(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
    tmp_path: Path,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-forged"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    completion = _verification_completion(context)
    _bind_verification(database, node_id="roadmap:verify", completion=completion)

    # A hand-inserted row that matches the bound context EXACTLY on every
    # structural field but was never signed by this runner's key.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO verification_receipts("
            "receipt_id, schema_version, gate_id, command, tree_hash, "
            "candidate_sha, dirty_patch_hash, dependency_hash, "
            "runner_fingerprint, exit_code, test_counts, duration_seconds, "
            "output_hash, signature, created_at) "
            "VALUES ('forged-verify', 2, ?, ?, ?, ?, ?, ?, ?, 0, '{}', 0.1, "
            "'output', 'not-a-real-signature', ?)",
            (
                gate_id,
                context["command"],
                context["tree_hash"],
                context["candidate_sha"],
                context["dirty_patch_hash"],
                context["dependency_hash"],
                context["runner_fingerprint"],
                NOW.isoformat(),
            ),
        )

    state_dir = tmp_path / "state"
    result = tick(database, now=NOW, state_dir=state_dir)
    assert result == []
    assert _state(database, "roadmap:verify") == "planned"

    reason = drift_report(database, project_key=PROJECT, state_dir=state_dir)[0][
        "reason"
    ]
    assert reason == "verification receipt failed attestation"


# --- 12. Packet 3: no validator available refuses completion, honestly -----


def test_no_receipt_validator_available_leaves_the_node_incomplete(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
    monkeypatch,
):
    """Without a ``state_dir`` -- neither injected nor derivable from the
    open connection's own database file (an in-memory database, say) -- and
    no injected ``receipt_validator``, no signature can ever be recomputed:
    a real, correctly signed, exactly matching receipt still cannot
    complete the node, and the honest reason is distinct from "no matching
    receipt exists at all"."""

    import hermes_orchestrator.graph_lifecycle as lifecycle_module

    monkeypatch.setattr(lifecycle_module, "_state_dir_of", lambda _connection: None)

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    store.upsert_node(node_id="roadmap:verify2", project_key=PROJECT, title="Gate2")
    gate_id = "gate-no-validator"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    completion = _verification_completion(context)

    # roadmap:verify is bound and run through the atomic Verifier path,
    # which supplies its OWN validator and completes normally.
    _bind_verification(database, node_id="roadmap:verify", completion=completion)
    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "done"

    # roadmap:verify2 is bound to the SAME already-existing, genuinely
    # attested receipt, but only reconciled through a bare ``tick`` with
    # no state_dir and no injected validator.
    _bind_verification(database, node_id="roadmap:verify2", completion=completion)
    result = tick(database, now=NOW)
    assert result == []
    assert _state(database, "roadmap:verify2") == "planned"

    reasons = {
        row["node_id"]: row["reason"]
        for row in drift_report(database, project_key=PROJECT)
    }
    assert reasons["roadmap:verify2"] == "verification receipt cannot be attested"


# --- 13. Packet 3: an injected receipt_validator overrides the default -----


def test_receipt_validator_is_injectable_and_overrides_the_default(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-injected"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    completion = _verification_completion(context)
    _bind_verification(database, node_id="roadmap:verify", completion=completion)
    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)

    # A second node bound to the exact SAME already-attested evidence,
    # reconciled directly through ``reconcile_in`` with an EXPLICITLY
    # injected validator -- never a real Verifier/state_dir.
    store.upsert_node(node_id="roadmap:verify2", project_key=PROJECT, title="Gate2")
    _bind_verification(database, node_id="roadmap:verify2", completion=completion)

    with database.transaction() as connection:
        refused = _reconcile_in(
            connection,
            node_id="roadmap:verify2",
            receipt_validator=lambda receipt_id, gate: False,
            now=NOW,
        )
    assert refused == []
    assert _state(database, "roadmap:verify2") == "planned"

    with database.transaction() as connection:
        allowed = _reconcile_in(
            connection,
            node_id="roadmap:verify2",
            receipt_validator=lambda receipt_id, gate: True,
            now=NOW,
        )
    assert len(allowed) == 1
    assert _state(database, "roadmap:verify2") == "done"


# --- 14. Packet 3: restart tick / repair sweep select the same evidence ----


def test_restart_tick_selects_the_same_evidence_and_writes_nothing_twice(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
    tmp_path: Path,
):
    """The node starts bound to evidence that ALREADY exists (the receipt
    was recorded before the binding, so the atomic ``run_verified`` path
    never touched this node) -- only a repair ``tick`` with a real
    ``state_dir`` can pick it up. A restart must select the exact SAME
    receipt/event and, replayed again, write nothing further."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-restart"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )
    assert _state(database, "roadmap:verify") == "planned"

    state_dir = tmp_path / "state"
    result = tick(database, now=NOW, state_dir=state_dir)
    assert len(result) == 1
    reconciled = database.execute(
        "SELECT payload_json FROM events WHERE event_type='work_graph.reconciled'"
    ).fetchone()
    payload = json.loads(reconciled["payload_json"])
    assert payload["evidence"]["receipt_id"] == receipt.receipt_id
    assert _state(database, "roadmap:verify") == "done"

    events_before = database.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    path = database.execute("PRAGMA database_list").fetchone()[2]
    reopened = Database.open(Path(path))
    try:
        again = tick(reopened, now=NOW + timedelta(minutes=2), state_dir=state_dir)
        assert again == []
        assert (
            reopened.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == events_before
        )
    finally:
        reopened.close()


# --- 15. Packet 4: a genuinely different context records fresh evidence ----


def test_a_different_receipt_context_records_one_new_event_and_reconciles_only_that(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify-a", project_key=PROJECT, title="Gate A")
    store.upsert_node(node_id="roadmap:verify-b", project_key=PROJECT, title="Gate B")
    gate_id = "gate-context-change"

    first_context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify-a",
        completion=_verification_completion(first_context),
    )
    first = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify-a") == "done"

    # A genuinely different dependency lockfile changes dependency_hash,
    # so the next receipt is content-addressed to a DIFFERENT id even
    # though gate_id, tree_hash and command are unchanged.
    (repo / "uv.lock").write_text("version = 2\n")
    second_context = verifier._context(repo, gate_id, PASS_COMMAND)
    assert second_context["dependency_hash"] != first_context["dependency_hash"]
    _bind_verification(
        database,
        node_id="roadmap:verify-b",
        completion=_verification_completion(second_context),
    )

    recorded_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='verification_receipt.recorded'"
    ).fetchone()[0]
    reconciled_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
    ).fetchone()[0]

    second = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert second.receipt_id != first.receipt_id

    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type='verification_receipt.recorded'"
        ).fetchone()[0]
        == recorded_before + 1
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
        == reconciled_before + 1
    )
    assert _state(database, "roadmap:verify-a") == "done"
    assert _state(database, "roadmap:verify-b") == "done"

    reconciled_b = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type='work_graph.reconciled' AND aggregate_id='roadmap:verify-b'"
        ).fetchone()[0]
    )
    assert reconciled_b["evidence"]["receipt_id"] == second.receipt_id


# --- 16. Packet 4: replaying the same receipt never advances the watermark -


def test_replaying_the_same_receipt_leaves_the_repair_watermark_unchanged(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-watermark"
    context = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context),
    )

    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "done"

    watermark_before = database.execute(
        "SELECT event_watermark FROM work_graph_repair WHERE singleton=1"
    ).fetchone()[0]

    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)  # replay

    watermark_after = database.execute(
        "SELECT event_watermark FROM work_graph_repair WHERE singleton=1"
    ).fetchone()[0]
    assert watermark_after == watermark_before
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
        == 1
    )
    # No repair work is left queued: a tick over the same state finds
    # nothing further to do.
    assert tick(database, now=NOW + timedelta(minutes=5)) == []


# --- 17. Packet 3 (Sol correction 03f54358): candidate identity is exact ---


def test_binding_to_candidate_a_stays_planned_at_candidate_b_same_tree(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    """Direct reproduction of Sol's evidenced defect: candidate A and
    candidate B (an empty commit on top of A) share one identical tree.
    A node bound to candidate A's exact context must stay planned when
    the same gate runs at candidate B, and complete only when it runs at
    exactly candidate A again."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify", project_key=PROJECT, title="Gate")
    gate_id = "gate-candidate-identity"

    candidate_a = _head_sha(repo)
    context_a = verifier._context(repo, gate_id, PASS_COMMAND)
    assert context_a["candidate_sha"] == candidate_a
    _bind_verification(
        database,
        node_id="roadmap:verify",
        completion=_verification_completion(context_a),
    )

    # Candidate B: an empty commit -- a genuinely different SHA, the
    # IDENTICAL tree.
    git(repo, "commit", "--allow-empty", "-qm", "candidate b")
    candidate_b = _head_sha(repo)
    assert candidate_b != candidate_a
    assert _tree_hash(repo) == context_a["tree_hash"]

    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "planned"
    reason = drift_report(database, project_key=PROJECT)[0]["reason"]
    assert reason == "waiting for exact verification receipt"

    # Back to EXACTLY candidate A (same tree, same commit) -- now the
    # bound context is reproduced exactly and the node completes.
    git(repo, "checkout", "-q", candidate_a)
    assert _head_sha(repo) == candidate_a

    verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify") == "done"


# --- 18. Packet 3: changing only candidate_sha yields one new receipt/event -


def test_changing_only_the_candidate_sha_yields_one_distinct_receipt_and_event(
    database,  # noqa: F811
    repo,  # noqa: F811
    verifier,
):
    """Before this correction an empty commit changed ONLY the candidate
    identity -- tree, dirty state, dependencies, runner and command were
    all unchanged -- and the receipt content-addressed to the SAME id
    (same_tree=True, same_receipt=True), so a node bound to the new
    candidate silently reused the earlier candidate's evidence. Rerunning
    at the SAME candidate stays idempotent (one receipt, one event, no
    duplicate successor signal); moving to a genuinely different
    candidate now records exactly ONE new, distinct receipt/event and
    fires exactly one new successor-release signal -- never a duplicate
    for the node that already completed under the earlier candidate."""

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: NOW)
    store.upsert_node(node_id="roadmap:verify-a", project_key=PROJECT, title="A")
    store.upsert_node(node_id="roadmap:verify-b", project_key=PROJECT, title="B")
    gate_id = "gate-candidate-sha-change"

    context_a = verifier._context(repo, gate_id, PASS_COMMAND)
    _bind_verification(
        database,
        node_id="roadmap:verify-a",
        completion=_verification_completion(context_a),
    )
    first = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert _state(database, "roadmap:verify-a") == "done"

    receipts_before = database.execute(
        "SELECT COUNT(*) FROM verification_receipts"
    ).fetchone()[0]
    recorded_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='verification_receipt.recorded'"
    ).fetchone()[0]
    reconciled_before = database.execute(
        "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
    ).fetchone()[0]

    # Idempotency at the SAME exact full context (including candidate_sha)
    # is unaffected: a replay at candidate A mints nothing new.
    replay = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
    assert replay.receipt_id == first.receipt_id
    assert (
        database.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0]
        == receipts_before
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type='verification_receipt.recorded'"
        ).fetchone()[0]
        == recorded_before
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
        == reconciled_before
    )

    # An empty commit changes ONLY candidate_sha.
    git(repo, "commit", "--allow-empty", "-qm", "candidate b")
    context_b = verifier._context(repo, gate_id, PASS_COMMAND)
    assert context_b["tree_hash"] == context_a["tree_hash"]
    assert context_b["dirty_patch_hash"] == context_a["dirty_patch_hash"]
    assert context_b["dependency_hash"] == context_a["dependency_hash"]
    assert context_b["runner_fingerprint"] == context_a["runner_fingerprint"]
    assert context_b["candidate_sha"] != context_a["candidate_sha"]
    _bind_verification(
        database,
        node_id="roadmap:verify-b",
        completion=_verification_completion(context_b),
    )

    second = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)

    # ONE distinct new receipt/event for the new candidate -- never a
    # collapse onto candidate A's receipt.
    assert second.receipt_id != first.receipt_id
    assert (
        database.execute("SELECT COUNT(*) FROM verification_receipts").fetchone()[0]
        == receipts_before + 1
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE "
            "event_type='verification_receipt.recorded'"
        ).fetchone()[0]
        == recorded_before + 1
    )
    # Exactly one new successor-release signal -- for roadmap:verify-b
    # only. roadmap:verify-a, already done under candidate A, is never
    # re-signaled as a duplicate.
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type='work_graph.reconciled'"
        ).fetchone()[0]
        == reconciled_before + 1
    )
    assert _state(database, "roadmap:verify-a") == "done"
    assert _state(database, "roadmap:verify-b") == "done"

    reconciled_b = json.loads(
        database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type='work_graph.reconciled' AND aggregate_id='roadmap:verify-b'"
        ).fetchone()[0]
    )
    assert reconciled_b["evidence"]["receipt_id"] == second.receipt_id
    assert reconciled_b["evidence"]["candidate_sha"] == context_b["candidate_sha"]


def test_default_validator_derives_the_state_dir_from_the_open_database(
    tmp_path: Path,
) -> None:
    """INFRA-339 packet 3 integration: callers that only hold the
    connection (daemon tick, work-graph tick/drift, completion barrier)
    attest receipts through the signing key beside state.db, with no
    state_dir threaded; an in-memory database yields no validator."""

    import sqlite3

    from hermes_orchestrator.graph_lifecycle import (
        _default_receipt_validator,
        _state_dir_of,
    )

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    opened = Database.open(state_dir / "state.db")
    try:
        with opened.transaction() as connection:
            assert _state_dir_of(connection) == state_dir.resolve()
            assert _default_receipt_validator(connection, None) is not None
    finally:
        opened.close()
    memory = sqlite3.connect(":memory:")
    try:
        assert _state_dir_of(memory) is None
        assert _default_receipt_validator(memory, None) is None
    finally:
        memory.close()


# --- 18. Sol correction 9422976a: schema-106 legacy verification bindings --
#
# migrations/0106_verification_receipt_candidate.sql added ``candidate_sha``
# only to ``verification_receipts`` -- never to a ``verification_receipt``
# policy already stored in ``work_node_bindings`` at schema 105. Before this
# correction, ``observe_binding`` indexed ``policy["candidate_sha"]``
# unconditionally and a disposable diagnostic reproduced a production
# ``KeyError: 'candidate_sha'`` the first time a restart/maintenance
# ``drift_report``/``tick`` walked such a legacy binding. These tests build
# exactly that schema-105 row, upgrade it, and prove the graph now stays
# conservatively incomplete -- never crashing, never falsely completing --
# until an explicit renewal supplies a proven candidate_sha.


def _seed_schema_105_legacy_binding(
    database_path: Path,
    *,
    node_id: str,
    gate_id: str,
    tree_hash: str,
    dependency_hash: str,
    runner_fingerprint: str,
    command: str,
) -> None:
    """Stage a database exactly as accepted lineage leaves it at schema 105
    (``_apply_through``, the same helper ``test_db.py`` uses for its own
    upgrade regressions), with one roadmap node bound to a
    ``verification_receipt`` policy carrying the other 7 keys but no
    ``candidate_sha`` at all -- the exact shape Sol's diagnostic built by
    removing only that key from an otherwise-complete ``completion_json``.
    """

    _apply_through(database_path, 105)
    node_row = {
        "project_key": PROJECT,
        "issue_id": None,
        "deliverable": None,
        "authorized": 1,
        "optional": 0,
        "owner_role": None,
        "claims_json": "[]",
    }
    legacy_policy = {
        "kind": "verification_receipt",
        "gate_id": gate_id,
        "tree_hash": tree_hash,
        "dirty_patch_hash": "",
        "dependency_hash": dependency_hash,
        "runner_fingerprint": runner_fingerprint,
        "command": command,
    }
    assert "candidate_sha" not in legacy_policy
    connection = sqlite3.connect(database_path)
    try:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, parked_reason, created_at, updated_at) "
            "VALUES (?, 1, ?, 'roadmap', ?, 'Gate', ?, ?, ?, 'planned', ?, ?, "
            "NULL, ?, ?)",
            (
                node_id,
                node_row["project_key"],
                node_row["issue_id"],
                node_row["deliverable"],
                node_row["authorized"],
                node_row["optional"],
                node_row["owner_role"],
                node_row["claims_json"],
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO work_node_bindings(node_id, execution_node, "
            "completion_json, revision, updated_at, scope_hash, "
            "checked_sequence, claims_json) VALUES (?, ?, ?, 1, ?, ?, 0, '[]')",
            (
                node_id,
                f"verification:{gate_id}",
                json.dumps(legacy_policy, sort_keys=True),
                NOW.isoformat(),
                scope_hash(node_row),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def test_schema_105_legacy_verification_binding_upgrades_without_crashing(
    tmp_path: Path,
) -> None:
    """Requirement 1: upgrading a schema-105 db holding a legacy
    ``verification_receipt`` binding must never crash ``drift_report`` or
    ``tick`` on the missing ``candidate_sha`` key, and must never complete
    the node from it."""

    database_path = tmp_path / "state.db"
    _seed_schema_105_legacy_binding(
        database_path,
        node_id="roadmap:legacy",
        gate_id="gate-legacy",
        tree_hash="a" * 40,
        dependency_hash="b" * 64,
        runner_fingerprint="runner-fp",
        command="pytest -q",
    )
    connection = sqlite3.connect(database_path)
    try:
        assert (
            connection.execute(
                "SELECT max(version) FROM schema_migrations"
            ).fetchone()[0]
            == 105
        )
    finally:
        connection.close()

    db = Database.open(database_path)
    try:
        assert db.schema_version() == 106
        report = drift_report(db, project_key=PROJECT)
        assert len(report) == 1
        assert report[0]["node_id"] == "roadmap:legacy"
        assert report[0]["evidence"] is None
        assert report[0]["drift"] is False
        assert report[0]["reason"] == LEGACY_VERIFICATION_REASON
        assert _state(db, "roadmap:legacy") == "planned"

        assert tick(db, now=NOW) == []
        assert _state(db, "roadmap:legacy") == "planned"
        # A second tick past the 60-second sweep threshold is equally inert.
        assert tick(db, now=NOW + timedelta(minutes=2)) == []
        assert _state(db, "roadmap:legacy") == "planned"
    finally:
        db.close()


def test_legacy_binding_never_satisfied_by_a_different_candidate_at_same_tree(
    tmp_path: Path,
) -> None:
    """Requirement 2: the legacy binding reports explicit renewal required
    and stays that way even once a schema-106 receipt exists at the exact
    same gate/tree/dirty/dependency/runner/command tuple the legacy policy
    names -- but under a DIFFERENT candidate_sha. A legacy policy has no
    proven candidate to compare against, so it can never be satisfied by
    ANY receipt, not merely a mismatched one."""

    database_path = tmp_path / "state.db"
    gate_id = "gate-legacy-2"
    tree_hash = "a" * 40
    dependency_hash = "b" * 64
    runner_fingerprint = "runner-fp"
    command = "pytest -q"
    _seed_schema_105_legacy_binding(
        database_path,
        node_id="roadmap:legacy2",
        gate_id=gate_id,
        tree_hash=tree_hash,
        dependency_hash=dependency_hash,
        runner_fingerprint=runner_fingerprint,
        command=command,
    )
    db = Database.open(database_path)
    try:
        with db.transaction() as connection:
            connection.execute(
                "INSERT INTO verification_receipts(receipt_id, schema_version, "
                "gate_id, command, tree_hash, candidate_sha, dirty_patch_hash, "
                "dependency_hash, runner_fingerprint, exit_code, test_counts, "
                "duration_seconds, output_hash, signature, created_at) VALUES "
                "('receipt-other-candidate', 1, ?, ?, ?, ?, '', ?, ?, 0, '{}', "
                "0.1, 'output-hash', 'signature', ?)",
                (
                    gate_id,
                    command,
                    tree_hash,
                    "c" * 40,
                    dependency_hash,
                    runner_fingerprint,
                    NOW.isoformat(),
                ),
            )
        report = drift_report(db, project_key=PROJECT)
        assert len(report) == 1
        assert report[0]["reason"] == LEGACY_VERIFICATION_REASON
        assert report[0]["drift"] is False
        assert tick(db, now=NOW) == []
        assert _state(db, "roadmap:legacy2") == "planned"
    finally:
        db.close()


def test_renewed_legacy_binding_completes_once_and_survives_restart(
    tmp_path: Path,
    repo,  # noqa: F811
):
    """Requirement 3: the supported way out of a legacy binding is an
    explicit renewal -- a fresh ``bind_node`` call with the complete 8-key
    policy (a proven, runner-measured ``candidate_sha`` included) at the
    binding's current revision. Once renewed, exact-candidate receipt
    completion and restart repair (``tick`` after reopening the Database)
    behave exactly as any ordinary ``verification_receipt`` binding does --
    completing once, and never a second time on replay."""

    node_id = "roadmap:legacy3"
    gate_id = "gate-legacy-renewal"
    database_path = tmp_path / "state.db"
    _seed_schema_105_legacy_binding(
        database_path,
        node_id=node_id,
        gate_id=gate_id,
        tree_hash="a" * 40,
        dependency_hash="b" * 64,
        runner_fingerprint="runner-fp",
        command="pytest -q",
    )
    state_dir = tmp_path / "state"
    db = Database.open(database_path)
    try:
        assert (
            drift_report(db, project_key=PROJECT, state_dir=state_dir)[0][
                "reason"
            ]
            == LEGACY_VERIFICATION_REASON
        )

        verifier = Verifier(
            db, events=EventStore(db), state_dir=state_dir, now=lambda: NOW
        )
        context = verifier._context(repo, gate_id, PASS_COMMAND)
        current_revision = db.execute(
            "SELECT revision FROM work_node_bindings WHERE node_id=?", (node_id,)
        ).fetchone()[0]

        bind_node(
            db,
            node_id=node_id,
            execution_node=f"verification:{gate_id}",
            completion=_verification_completion(context),
            expected_revision=current_revision,
            now=NOW,
        )
        # Renewal alone (no matching receipt yet) never completes it.
        renewed_report = drift_report(db, project_key=PROJECT, state_dir=state_dir)
        assert renewed_report[0]["reason"] != LEGACY_VERIFICATION_REASON
        assert _state(db, node_id) == "planned"

        receipt = verifier.run_verified(repo, gate_id=gate_id, command=PASS_COMMAND)
        assert _state(db, node_id) == "done"
        reconciled = json.loads(
            db.execute(
                "SELECT payload_json FROM events WHERE "
                "event_type='work_graph.reconciled' AND aggregate_id=?",
                (node_id,),
            ).fetchone()[0]
        )
        assert reconciled["evidence"]["receipt_id"] == receipt.receipt_id
        assert reconciled["evidence"]["candidate_sha"] == context["candidate_sha"]

        events_before = db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
    finally:
        db.close()

    # Restart repair: reopening and ticking again completes nothing a
    # second time -- the node is already done and no new event is written.
    reopened = Database.open(database_path)
    try:
        again = tick(reopened, now=NOW + timedelta(minutes=2), state_dir=state_dir)
        assert again == []
        assert (
            reopened.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            == events_before
        )
        assert _state(reopened, node_id) == "done"
    finally:
        reopened.close()
