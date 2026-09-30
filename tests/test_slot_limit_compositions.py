"""INFRA-358 correction 87a3de02 packet 2 (Important), narrowed by
correction b952aaad packet 2: prove the configured Builder slot limit
reaches the production compositions that had no real, narrowed-
configuration test before this file:

1. the harness lane's one-shot ``target-issue --lane harness``
   follow-up (harness-TARGET only -- see the module note on
   ``test_harness_target_refuses_the_next_slot_under_a_narrowed_
   settings_limit`` for why its own ACK is never driven here).
2. the residual same-scope continuation
   (``completion-dispose --disposition same_scope``).
3. the explicit ``target-issue-ack`` composition, driven with a REAL
   lease-bearing composed development target (never the harness
   lane's lease-less packet, which is refused before the capacity
   guard is ever reached) -- ``test_target_issue_ack_reaches_the_
   configured_capacity_guard_with_a_real_lease_bearing_packet``.

Every test drives the REAL CLI entry point (``hermes_orchestrator.cli.
main``) against a real, file-backed ``Settings`` loaded from
``config/policies.yaml`` (``configured_repo`` + ``_narrow_throughput``)
-- never a bare ``execution_occupancy.configured_slot_limit`` call and
never a manually supplied integer standing in for it. The fixtures
below are imported, not copied, from ``tests.test_cli`` and
``tests.test_execution_occupancy``.
"""

from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

from hermes_orchestrator.cells import (
    MAX_DEVELOPMENT_ISSUE_LANES,
    development_lane_saturated,
)
from hermes_orchestrator.db import Database
from tests.test_cli import (
    _FakeTargetWorktreeGit,
    _harness_followup_arguments,
    _insert_live_worker,
    _insert_occupying_issue,
    _narrow_throughput,
    _narrowed_cap_dispatch_writes,
    _seed_blocking_claim,
    _seed_harness_followup_fixture,
    _seed_residual_same_scope_seat,
    _seed_target_issue_fixture,
    _write_topology_with_harness_lead,
    base_arguments,
    invoke,
)

#: A fixed, valid session id reused by every test in this file -- the
#: exact default ``_seed_target_issue_fixture`` seeds a live worker
#: binding for, so composing and ACKing a real development target
#: needs no override.
SESSION_ID = "11111111-2222-4333-8444-555555555555"


class _InProgressLinearReads:
    """A live, non-terminal Linear read -- ``target_harness_followup``
    (INFRA-230) refuses closed on a terminal or unreadable status, so
    every harness-lane test needs one of these to reach its own
    predicates at all."""

    def get_issue(self, issue_id: str) -> object:
        return types.SimpleNamespace(status="In Progress")


def test_harness_target_ignores_occupying_issues_under_a_narrowed_settings_limit(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-358 capacity guard this test used to prove: issue TARGETING
    -- development or harness -- no longer holds or checks a worker
    slot at all, under any configured limit, narrowed or not.
    ``cells._activate_issue_transaction``/``issue_targeting`` removed
    their "development lane saturated" refusal entirely; only an
    actual child launch (``SubagentPackets.reserve``) is still
    capacity-gated, against project-wide ACTIVE WORKERS
    (``execution_occupancy.active_workers``), never against
    ``admitted_issues`` lifecycle rows like ``_insert_occupying_issue``
    seeds here.

    This test proves the negative directly: with the configured limit
    narrowed to 1 and one OTHER issue already "occupying" a
    ``admitted_issues``/work-claim lifecycle slot (the OLD counted
    entity), the harness follow-up for a second issue still succeeds
    immediately -- there is no capacity refusal left to trigger.
    """

    import hermes_orchestrator.cli as cli_module

    repo_root, state_dir = configured_repo
    _write_topology_with_harness_lead(repo_root)
    _narrow_throughput(repo_root, 1)
    invoke([*base_arguments(configured_repo), "init"])
    _seed_harness_followup_fixture(state_dir, issue_id="INFRA-269")

    monkeypatch.setattr(
        cli_module, "_LazyLinearReads", lambda keychain: _InProgressLinearReads()
    )

    database = Database.open(state_dir / "state.db")
    try:
        _insert_occupying_issue(
            database, issue_id="INFRA-1", state="in_development"
        )
        # Neither the contract bound nor the narrowed configured limit
        # is saturated by a lifecycle-only "occupying" issue any more --
        # ``development_lane_saturated`` is now a CLI-pacing-only alias
        # of ``worker_slots_saturated``, which reads live executions and
        # reservations, never ``admitted_issues``.
        assert (
            development_lane_saturated(
                database,
                project_key="demo",
                issue_id="INFRA-269",
                limit=MAX_DEVELOPMENT_ISSUE_LANES,
            )
            is False
        )
        assert (
            development_lane_saturated(
                database, project_key="demo", issue_id="INFRA-269", limit=1
            )
            is False
        )
    finally:
        database.close()

    # The harness follow-up succeeds immediately -- it activates in the
    # SAME transaction as its publish: there is no separate ACK step
    # for its OWN activation, and no capacity refusal to work around.
    published = invoke(
        _harness_followup_arguments(
            configured_repo, "--assignment-kind", "harness_validation"
        )
    )
    assert published.exit_code == 0, published.output

    database = Database.open(state_dir / "state.db")
    try:
        issue_row = database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = 'INFRA-269'"
        ).fetchone()
        assert str(issue_row["state"]) == "in_development"
        claim_row = database.execute(
            "SELECT state FROM work_claims WHERE issue_id = 'INFRA-269' "
            "AND role = 'harness'"
        ).fetchone()
        assert claim_row is not None and str(claim_row["state"]) == "active"
        assignment_row = database.execute(
            "SELECT assignment_id, state, worktree_lease_id, work_claim_id "
            "FROM lead_assignments WHERE issue_id = 'INFRA-269'"
        ).fetchone()
        assert str(assignment_row["state"]) == "published"
        # The architectural fact this whole test is built on: a
        # harness follow-up's own packet never carries a lease or a
        # ``lead_assignments``-tracked claim id -- its work claim is
        # opened directly by ``target_harness_followup``, never
        # threaded back onto the packet the way the development lane's
        # composed target is.
        assert assignment_row["worktree_lease_id"] is None
        assert assignment_row["work_claim_id"] is None
    finally:
        database.close()

    # --- replay is idempotent ------------------------------------------
    replay_target = invoke(
        _harness_followup_arguments(
            configured_repo, "--assignment-kind", "harness_validation"
        )
    )
    assert replay_target.exit_code == 1, replay_target.output
    # INFRA-269 already transitioned to ``in_development`` (the harness
    # follow-up's own one-shot activation above), so the "not admitted"
    # predicate refuses this replay -- zero writes, and nothing to do
    # with capacity.
    assert "is not admitted for project" in replay_target.output


def test_residual_same_scope_continuation_ignores_occupying_issues(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-358 capacity guard this test used to require: the residual
    same-scope continuation (``completion-dispose --disposition
    same_scope``, ``residual_dispositions.ResidualDispositionStore.
    _apply_same_scope`` -> ``issue_targeting.compose_issue_target_in``)
    is issue-dispatch-shaped, and issue dispatch no longer holds or
    checks a worker slot at all -- ``_prove_development_target``'s
    ``residual_continuation=True`` branch never called ``development_
    lane_saturated`` even before this revision (a real pre-existing
    gap the prior version of this test documented and left unfixed);
    INFRA-359 makes that the CORRECT, permanent behavior instead of a
    gap: no capacity re-proof belongs on this path, narrowed limit or
    not, because an admitted issue's own dispatch never held a worker
    slot to re-prove in the first place.

    This test proves the continuation succeeds immediately under the
    narrowed limit with another issue "occupying" a lifecycle slot
    (the OLD counted entity) -- there is no refusal left to encode.
    """

    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(cli_module, "WorktreeGit", _FakeTargetWorktreeGit)

    repo_root, state_dir = configured_repo
    _narrow_throughput(repo_root, 1)

    add = invoke(
        [
            *base_arguments(configured_repo),
            "queue-add",
            "ENG-7",
            "--project",
            "demo",
            "--priority",
            "2",
            "--operator-instruction",
            "chat-7",
            "--json",
        ]
    )
    assert add.exit_code == 0, add.output

    database = Database.open(state_dir / "state.db")
    try:
        _seed_blocking_claim(database, issue_id="ENG-7")
    finally:
        database.close()
    _seed_residual_same_scope_seat(configured_repo, issue_id="ENG-7")

    database = Database.open(state_dir / "state.db")
    try:
        _insert_occupying_issue(
            database, issue_id="INFRA-1", state="in_development"
        )
        # Neither the narrowed configured limit nor the contract bound
        # is saturated by a lifecycle-only "occupying" issue -- see
        # this test's docstring.
        assert (
            development_lane_saturated(
                database, project_key="demo", issue_id="ENG-7", limit=1
            )
            is False
        )
        assert (
            development_lane_saturated(
                database,
                project_key="demo",
                issue_id="ENG-7",
                limit=MAX_DEVELOPMENT_ISSUE_LANES,
            )
            is False
        )
    finally:
        database.close()

    disposed = invoke(
        [
            *base_arguments(configured_repo),
            "completion-dispose",
            "ENG-7",
            "--project",
            "demo",
            "--disposition",
            "same_scope",
            "--decided-by",
            "operator-1",
            "--json",
        ]
    )

    # The continuation succeeds immediately: there is no capacity
    # refusal left on this path under any configured limit.
    assert disposed.exit_code == 0, disposed.output

    database = Database.open(state_dir / "state.db")
    try:
        row = database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-7'"
        ).fetchone()
        assert str(row["state"]) == "in_development"
    finally:
        database.close()


def _capacity_guard_snapshot(
    database: Database, *, assignment_id: str, issue_id: str
) -> tuple[object, ...]:
    """Everything ``acknowledge_target_in`` (issue_targeting.py
    ~891-1110) could possibly touch on a successful ACK, snapshotted
    together so a before/after comparison proves a refusal left
    LITERALLY nothing changed -- not merely the four dispatch-write
    counters ``_narrowed_cap_dispatch_writes`` tracks.

    Covers, in order: the shared dispatch-write counters (lead_
    assignments/work_claims/worktree_leases counts plus the composed-
    target event-type counts); the total row count in ``events``
    (catches ``assignment.acknowledged`` and ``issue.started``, the two
    events ``acknowledge_in``/``activate_admitted_issue_in`` append on
    success, neither of which is one of ``_narrowed_cap_dispatch_
    writes``'s own five named event types); the full ``lead_
    assignments`` row for this exact packet (state, acknowledged_at,
    the claim/lease ids, package hash and seat generation --
    everything ``LeadAssignments.acknowledge_in`` and the original
    compose could have written); and the ``admitted_issues`` row
    (state, updated_at) for this exact issue -- the transition
    ``activate_admitted_issue_in`` stages last.
    """

    return (
        _narrowed_cap_dispatch_writes(database),
        int(database.scalar("SELECT count(*) FROM events")),
        tuple(
            database.execute(
                "SELECT assignment_id, state, acknowledged_at, package_hash, "
                "seat_generation, worktree_lease_id, work_claim_id, updated_at "
                "FROM lead_assignments WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
        ),
        tuple(
            database.execute(
                "SELECT state, updated_at FROM admitted_issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
        ),
    )


def test_target_issue_ack_ignores_occupying_issues_with_a_real_lease_bearing_packet(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-358 capacity guard this test used to require:
    ``activate_admitted_issue_in``'s commit-time ``development_lane_
    saturated`` re-proof (cells.py, the block inside
    ``_activate_issue_transaction``) is REMOVED entirely -- issue
    dispatch/ACK activation no longer holds or checks a worker slot,
    under any configured limit.

    This test drives the REAL development-lane composition --
    ``target-issue`` (:func:`issue_targeting.compose_issue_target`)
    publishes a packet that DOES carry a live worktree lease and work
    claim (INFRA-294) -- and proves the later ``target-issue-ack``
    activates immediately even while another issue "occupies" a
    lifecycle slot (the OLD counted entity) under a configured limit
    of 1:

    1. With the configured limit narrowed to 1, ``target-issue``
       composes a real target for ENG-77: a published packet naming a
       live worktree lease and work claim, and the issue is untouched
       (still ``queued``) -- composing never activates.
    2. One other issue occupies an ``admitted_issues``/work-claim
       lifecycle slot -- ``development_lane_saturated`` is False under
       BOTH the contract bound and the narrowed limit (it counts
       WORKERS now, and this fixture creates none).
    3. The explicit ``target-issue-ack`` against ENG-77's own packet
       activates immediately: ENG-77 moves to ``in_development``, the
       packet to ``acknowledged``, and exactly one ``issue.started`` is
       journaled for ENG-77.
    4. The exact same ACK is replayed again: idempotent -- the packet
       is no longer ``published`` so the CLI refuses it again (the
       same "was not acknowledged" shape
       ``test_duplicate_confirmation_after_success_has_no_second_
       effect`` proves at the unit level), and nothing changed.
    """

    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(
        cli_module, "_LazyLinearReads", lambda keychain: _InProgressLinearReads()
    )
    monkeypatch.setattr(cli_module, "WorktreeGit", _FakeTargetWorktreeGit)

    repo_root, state_dir = configured_repo
    _narrow_throughput(repo_root, 1)
    invoke([*base_arguments(configured_repo), "init"])
    _seed_target_issue_fixture(state_dir, issue_id="ENG-77", session_id=SESSION_ID)

    target_issue_arguments = [
        *base_arguments(configured_repo),
        "target-issue",
        "ENG-77",
        "--project",
        "demo",
        "--cell",
        "cell-demo",
        "--session",
        SESSION_ID,
        "--instruction",
        "implement the narrowed-cap ack fixture",
        "--json",
    ]

    # --- 1. capacity available: compose the real lease-bearing target -
    composed = invoke(target_issue_arguments)
    assert composed.exit_code == 0, composed.output
    payload = json.loads(composed.stdout)
    assignment_id = str(payload["assignment_id"])
    assert payload["worktree_lease_id"]
    assert payload["work_claim_id"]

    database = Database.open(state_dir / "state.db")
    try:
        assignment_row = database.execute(
            "SELECT state, worktree_lease_id, work_claim_id "
            "FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        assert str(assignment_row["state"]) == "published"
        # The architectural fact this test is built on: a real
        # development target, unlike the harness lane's, always names
        # its exact lease and claim -- the ACK below reaches the
        # capacity guard precisely because neither is NULL.
        assert assignment_row["worktree_lease_id"] is not None
        assert assignment_row["work_claim_id"] is not None
        issue_row = database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-77'"
        ).fetchone()
        assert str(issue_row["state"]) == "queued"
    finally:
        database.close()

    # --- 2. one other issue occupies a lifecycle slot only -------------
    database = Database.open(state_dir / "state.db")
    try:
        _insert_occupying_issue(
            database, issue_id="INFRA-1", state="in_development"
        )
        # Neither the contract bound nor the narrowed configured limit
        # is saturated by a lifecycle-only "occupying" issue -- see
        # this test's docstring.
        assert (
            development_lane_saturated(
                database,
                project_key="demo",
                issue_id="ENG-77",
                limit=MAX_DEVELOPMENT_ISSUE_LANES,
            )
            is False
        )
        assert (
            development_lane_saturated(
                database, project_key="demo", issue_id="ENG-77", limit=1
            )
            is False
        )
    finally:
        database.close()

    ack_arguments = [
        *base_arguments(configured_repo),
        "target-issue-ack",
        assignment_id,
        "--session",
        SESSION_ID,
        "--json",
    ]

    # --- 3. the explicit ACK activates immediately ----------------------
    activated = invoke(ack_arguments)
    assert activated.exit_code == 0, activated.output
    ack_payload = json.loads(activated.stdout)
    assert ack_payload["activated"] is True
    assert ack_payload["issue_id"] == "ENG-77"

    database = Database.open(state_dir / "state.db")
    try:
        issue_row = database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-77'"
        ).fetchone()
        assert str(issue_row["state"]) == "in_development"
        assignment_row = database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        assert str(assignment_row["state"]) == "acknowledged"
        assert (
            int(
                database.scalar(
                    "SELECT count(*) FROM events WHERE event_type = "
                    "'issue.started' AND aggregate_id = 'ENG-77'"
                )
            )
            == 1
        )
        after_activation = _capacity_guard_snapshot(
            database, assignment_id=assignment_id, issue_id="ENG-77"
        )
    finally:
        database.close()

    # --- 4. replaying the exact same ACK is idempotent ------------------
    replay = invoke(ack_arguments)
    assert replay.exit_code == 1, replay.output
    # The packet is no longer ``published`` (it is ``acknowledged``), so
    # ``acknowledge_target`` refuses before it ever re-enters activation
    # -- the same zero-second-effect shape
    # ``test_duplicate_confirmation_after_success_has_no_second_effect``
    # proves at the unit level.
    assert "was not acknowledged or could not be activated" in replay.output

    database = Database.open(state_dir / "state.db")
    try:
        assert (
            _capacity_guard_snapshot(
                database, assignment_id=assignment_id, issue_id="ENG-77"
            )
            == after_activation
        )
        assert (
            int(
                database.scalar(
                    "SELECT count(*) FROM events WHERE event_type = "
                    "'issue.started' AND aggregate_id = 'ENG-77'"
                )
            )
            == 1
        )
    finally:
        database.close()


def test_target_issue_ack_activates_while_every_worker_slot_is_full(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-593 (Coordinator, 28 Sep): targeting and activation must
    agree. ``target-issue`` never refuses on worker headroom (INFRA-359),
    so the ACK that activates the composed target must not either:
    capacity is measured in active workers, and an issue, its assignment
    and its claim consume no slot. With the configured limit narrowed to
    1 and that one slot held by a LIVE worker of the same seat, the real
    ``target-issue-ack`` still activates the published target."""

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.execution_occupancy import (
        active_workers,
        worker_slots_saturated,
    )

    monkeypatch.setattr(
        cli_module, "_LazyLinearReads", lambda keychain: _InProgressLinearReads()
    )
    monkeypatch.setattr(cli_module, "WorktreeGit", _FakeTargetWorktreeGit)

    repo_root, state_dir = configured_repo
    _narrow_throughput(repo_root, 1)
    invoke([*base_arguments(configured_repo), "init"])
    _seed_target_issue_fixture(state_dir, issue_id="ENG-77", session_id=SESSION_ID)
    composed = invoke(
        [
            *base_arguments(configured_repo),
            "target-issue",
            "ENG-77",
            "--project",
            "demo",
            "--cell",
            "cell-demo",
            "--session",
            SESSION_ID,
            "--instruction",
            "implement ENG-77 while the seat's only slot is busy",
            "--json",
        ]
    )
    assert composed.exit_code == 0, composed.output
    assignment_id = str(json.loads(composed.stdout)["assignment_id"])

    database = Database.open(state_dir / "state.db")
    try:
        _insert_live_worker(database, session_id=SESSION_ID)
        assert active_workers(database, project_key="demo").count == 1
        assert worker_slots_saturated(database, project_key="demo", limit=1)
    finally:
        database.close()

    activated = invoke(
        [
            *base_arguments(configured_repo),
            "target-issue-ack",
            assignment_id,
            "--session",
            SESSION_ID,
            "--json",
        ]
    )
    assert activated.exit_code == 0, activated.output
    assert json.loads(activated.stdout)["activated"] is True

    database = Database.open(state_dir / "state.db")
    try:
        assert (
            str(
                database.scalar(
                    "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-77'"
                )
            )
            == "in_development"
        )
        assert (
            str(
                database.scalar(
                    "SELECT state FROM lead_assignments WHERE assignment_id = ?",
                    (assignment_id,),
                )
            )
            == "acknowledged"
        )
        # The worker that filled the slot is untouched.
        assert active_workers(database, project_key="demo").count == 1
    finally:
        database.close()
