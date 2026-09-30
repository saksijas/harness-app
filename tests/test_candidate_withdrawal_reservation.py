"""INFRA-358 correction 87a3de02 P1.

``register_wake`` atomically retires a correction (state ``resolved``)
the instant the reserved replacement candidate's wake is registered --
but its reservation event stays active. ``CandidateWithdrawal.
withdraw_stale_submission`` (the only previously-supported withdrawal)
called ``release_correction_reservation_in`` on that already-resolved
row, which raised a raw ``CorrectionBindingRefused`` the CLI never
caught, rolling back the whole withdrawal (wake terminalization AND
lease return) with an untyped crash. Withdrawal of a REGISTERED reserved
candidate was therefore impossible, and withdrawal BEFORE registration
(reservation held, maybe a manifest written, no wake) had no supported
entry point at all.

This module proves both repaired paths, through their real production
entry points and real transactions:

* ``lead_outbox.withdraw_correction_reservation_in`` -- the one
  lifecycle function that reinstates a RESOLVED correction to its
  ``predecessor_state`` and releases the reservation, or (if the
  correction was never resolved) simply releases it -- via
  ``CandidateWithdrawal.withdraw_stale_submission`` and the CLI
  ``candidate-withdraw`` command.
* ``CandidateWithdrawal.withdraw_unregistered_reservation`` -- the new
  pre-registration withdrawal -- via the service directly and the CLI
  ``candidate-withdraw --before-registration`` command.

Review contract (see the final report for the full statement).
"""

from __future__ import annotations

import asyncio
import json
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.candidate_withdrawal import (
    CandidateWithdrawal,
    LaneHeadMeasurement,
    WithdrawalRefused,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import CandidateEmitter, ResolvedLane
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.lead_outbox import (
    CORRECTION_NOT_ACTIVE,
    CORRECTION_REINSTATED_EVENT,
    CORRECTION_RESERVATION_RELEASED_EVENT,
    CORRECTION_RESOLVED_EVENT,
    CorrectionBindingRefused,
    CorrectionRetirementRefused,
    active_correction_reservation_in,
    correction_reservation_epoch_in,
    prove_correction_binding,
    reserve_correction_binding_in,
    retire_correction_in,
)
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.test_cli import (
    _FakeCandidateProbe,
    _patch_candidate_probe,
    base_arguments,
    invoke,
)
from tests.test_emission import BASE, FakeGitRunner, _full_context, _package_snapshot
from tests.test_execution_occupancy import (  # noqa: F401
    ANCESTRY,
    NOW,
    PARENT_SHA,
    PROJECT,
    RACE_LOSER_SHA,
    RACE_WINNER_SHA,
    REPLACEMENT_SHA,
    SECOND_PARENT_SHA,
    acknowledge_correction,
    build_merger,
    database,
    hand_off_to_review,
    prove_binding,
    register_candidate_wake,
    repo,
    return_correction,
    seed_cell,
    seed_issue,
    seed_reviewer_channel,
    seed_worktree_lease,
    start_builder_attempt,
)

ISSUE_ID = "ENG-1"
BRANCH = "feature/eng-1"


def _fixture(database: Database, repo) -> str:  # noqa: F811
    """One Builder attempt handed off to review with a returned,
    acknowledged correction on ``PARENT_SHA`` -- the same shape
    ``TestTwoReplacementCandidatesRaceTheSameCorrection._fixture``
    builds, minus the reviewer channel (a claimed wake is not the
    pending/unattempted shape a withdrawal needs) and WITH the
    acknowledgement a Builder implementing a fix genuinely leaves.
    """

    seed_cell(database)
    seed_issue(database, ISSUE_ID, state="in_development")
    start_builder_attempt(database, ISSUE_ID)
    hand_off_to_review(database, ISSUE_ID)
    register_candidate_wake(
        database,
        repo,
        issue_id=ISSUE_ID,
        candidate_sha=PARENT_SHA,
        event_id="evt-parent",
        prove=False,
    )
    correction_id = return_correction(database, ISSUE_ID, reviewed_sha=PARENT_SHA)
    acknowledge_correction(database, correction_id)
    return correction_id


def _register_replacement(
    database: Database,  # noqa: F811
    repo,  # noqa: F811
    *,
    correction_id: str,
    candidate_sha: str,
    event_id: str,
) -> str:
    """Reserve + write manifest + register wake for one replacement --
    the real production sequence, minus a reviewer channel (so the
    fresh wake lands ``pending``/unclaimed, never ``claimed``).
    """

    binding = prove_binding(
        database,
        issue_id=ISSUE_ID,
        branch=BRANCH,
        candidate_sha=candidate_sha,
        correction_id=correction_id,
    )
    assert binding is not None
    _registration, event = register_candidate_wake(
        database,
        repo,
        issue_id=ISSUE_ID,
        candidate_sha=candidate_sha,
        event_id=event_id,
        binding=binding,
        reserve=True,
    )
    return event.event_id


def _sol_owned_lease(
    database: Database,  # noqa: F811
    repo,  # noqa: F811
    candidate_sha: str,
    *,
    writer_ref: str = "thread-x:1",
) -> str:
    lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
    leases = WorktreeLeases(database, EventStore(database))
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=writer_ref,
        observed_head=candidate_sha,
        tree_clean=True,
        submitted_candidate_sha=candidate_sha,
    )
    return lease_id


def _snapshot(database: Database, table: str) -> list[dict[str, object]]:  # noqa: F811
    return [
        dict(row)
        for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
    ]


def _all_snapshots(
    database: Database,  # noqa: F811
) -> dict[str, list[dict[str, object]]]:
    return {
        table: _snapshot(database, table)
        for table in (
            "events",
            "lead_corrections",
            "wake_deliveries",
            "worktree_leases",
            "reviews",
        )
    }


def _good_probe() -> _FakeCandidateProbe:
    return _FakeCandidateProbe(
        measurement=LaneHeadMeasurement(
            local_branch=BRANCH,
            local_head=PARENT_SHA,
            remote_head=PARENT_SHA,
            tree_clean=True,
        )
    )


# ---------------------------------------------------------------------------
# 1. Pending-wake withdrawal of a REGISTERED reserved candidate.
# ---------------------------------------------------------------------------


class TestPendingWakeWithdrawalReinstatesTheCorrection:
    def test_service_reinstates_releases_and_frees_the_epoch_for_a_rival(
        self, database: Database, repo  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        replacement_event_id = _register_replacement(
            database,
            repo,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            event_id="evt-replacement",
        )
        lease_id = _sol_owned_lease(database, repo, REPLACEMENT_SHA)

        # The correction is retired (resolved). INFRA-359: a correction
        # never holds a worker slot in either state; the count stays
        # zero across the withdrawal below.
        assert active_workers(database, project_key=PROJECT).count == 0

        # A second, unrelated correction on the same issue/branch, for a
        # DIFFERENT reviewed sha -- isolation across both withdrawals.
        # Created AFTER the empty-occupancy proof above so it never
        # masks whether the reinstatement below is what re-occupies the
        # slot.
        other_correction_id = return_correction(
            database, ISSUE_ID, reviewed_sha=SECOND_PARENT_SHA
        )
        other_before = dict(
            database.execute(
                "SELECT * FROM lead_corrections WHERE correction_id = ?",
                (other_correction_id,),
            ).fetchone()
        )

        service = CandidateWithdrawal(
            database, EventStore(database), _good_probe(), now=lambda: NOW
        )
        outcome = service.withdraw_stale_submission(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            event_id=replacement_event_id,
            candidate_sha=REPLACEMENT_SHA,
            lease_id=lease_id,
            expected_writer_ref="thread-x:1",
            expected_writer_generation=2,
            expected_restored_head=PARENT_SHA,
            reason="withdrawing mistaken replacement",
        )
        assert outcome.kind == "withdrawn"

        wake = database.execute(
            "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
            (PROJECT, replacement_event_id),
        ).fetchone()
        assert wake["state"] == "rejected"
        assert wake["attempts"] == 0

        lease = database.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        assert lease["writer_role"] == "builder"
        assert lease["writer_generation"] == 3  # 2 (post-transfer) + 1
        assert lease["submitted_candidate_sha"] is None

        correction_row = database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
        assert correction_row["state"] == "acknowledged"

        assert (
            len(
                database.execute(
                    "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ?",
                    (CORRECTION_REINSTATED_EVENT, correction_id),
                ).fetchall()
            )
            == 1
        )
        assert (
            len(
                database.execute(
                    "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ?",
                    (CORRECTION_RESERVATION_RELEASED_EVENT, correction_id),
                ).fetchall()
            )
            == 1
        )

        assert (
            active_correction_reservation_in(
                database, project_key=PROJECT, correction_id=correction_id
            )
            is None
        )
        assert active_workers(database, project_key=PROJECT).count == 0

        other_after = dict(
            database.execute(
                "SELECT * FROM lead_corrections WHERE correction_id = ?",
                (other_correction_id,),
            ).fetchone()
        )
        assert other_after == other_before

        # A DIFFERENT replacement may now reserve at epoch 1 and retire
        # the correction again -- exactly once for this new epoch.
        rival_binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_WINNER_SHA,
            correction_id=correction_id,
        )
        assert rival_binding is not None
        with database.transaction() as connection:
            rival_reservation = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=rival_binding,
                candidate_sha=RACE_WINNER_SHA,
                replacement_event_id="evt-rival",
                now=NOW,
            )
        assert rival_reservation.epoch == 1

        register_candidate_wake(
            database,
            repo,
            issue_id=ISSUE_ID,
            candidate_sha=RACE_WINNER_SHA,
            event_id="evt-rival",
            binding=rival_binding,
            reserve=False,
        )
        resolved_events = database.execute(
            "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ?",
            (CORRECTION_RESOLVED_EVENT, correction_id),
        ).fetchall()
        assert len(resolved_events) == 2

        # The withdrawn candidate can never retire it again.
        with pytest.raises(CorrectionBindingRefused) as refused:
            prove_binding(
                database,
                issue_id=ISSUE_ID,
                branch=BRANCH,
                candidate_sha=REPLACEMENT_SHA,
                correction_id=correction_id,
            )
        assert refused.value.code == CORRECTION_NOT_ACTIVE

        # Pre-submission critique on correction 87a3de02 P1: the
        # withdrawn candidate's STALE retirement identity -- its own
        # sha and event, which a resolved event from epoch 0 still
        # names -- must never read as a replay of the rival's epoch-1
        # retirement. Only the currently active reservation decides,
        # so the stale handoff is refused with zero writes.
        events_before = int(database.scalar("SELECT COUNT(*) FROM events"))
        with (
            pytest.raises(CorrectionRetirementRefused) as stale,
            database.transaction() as connection,
        ):
            retire_correction_in(
                connection,
                EventStore(database),
                project_key=PROJECT,
                correction_id=correction_id,
                issue_id=ISSUE_ID,
                branch=BRANCH,
                reviewed_sha=PARENT_SHA,
                payload_sha256=str(rival_binding["payloadSha256"]),
                replacement_candidate_sha=REPLACEMENT_SHA,
                replacement_event_id=replacement_event_id,
                now=NOW,
            )
        assert "reserved by replacement candidate" in str(stale.value)
        assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before
        # ... while the rival's own replay of its retirement is still a
        # pure no-op (same result, nothing journaled).
        with database.transaction() as connection:
            replay = retire_correction_in(
                connection,
                EventStore(database),
                project_key=PROJECT,
                correction_id=correction_id,
                issue_id=ISSUE_ID,
                branch=BRANCH,
                reviewed_sha=PARENT_SHA,
                payload_sha256=str(rival_binding["payloadSha256"]),
                replacement_candidate_sha=RACE_WINNER_SHA,
                replacement_event_id="evt-rival",
                now=NOW,
            )
        assert replay.replayed is True
        assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before

    def test_cli_withdraws_reinstates_and_releases(
        self, configured_repo: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_root, state_dir = configured_repo
        database = Database.open(state_dir / "state.db")  # noqa: F811
        try:
            correction_id = _fixture(database, repo_root)
            replacement_event_id = _register_replacement(
                database,
                repo_root,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                event_id="evt-replacement-cli",
            )
            lease_id = _sol_owned_lease(database, repo_root, REPLACEMENT_SHA)
        finally:
            database.close()

        _patch_candidate_probe(monkeypatch, _good_probe())

        result = invoke(
            [
                *base_arguments(configured_repo),
                "candidate-withdraw",
                "--project",
                PROJECT,
                "--issue",
                ISSUE_ID,
                "--event",
                replacement_event_id,
                "--sha",
                REPLACEMENT_SHA,
                "--lease",
                lease_id,
                "--writer-ref",
                "thread-x:1",
                "--writer-generation",
                "2",
                "--restored-head",
                PARENT_SHA,
                "--reason",
                "withdrawing mistaken replacement",
                "--json",
            ]
        )
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["kind"] == "withdrawn"

        database = Database.open(state_dir / "state.db")
        try:
            wake = database.execute(
                "SELECT state FROM wake_deliveries WHERE project_key = ? "
                "AND event_id = ?",
                (PROJECT, replacement_event_id),
            ).fetchone()
            assert wake["state"] == "rejected"
            correction_row = database.execute(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
            assert correction_row["state"] == "acknowledged"
            assert active_workers(database, project_key=PROJECT).count == 0
        finally:
            database.close()

    def test_cli_refuses_correction_release_refused_when_the_reservation_is_stale(
        self, configured_repo: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A defense-in-depth proof: the reserved candidate's own
        resolved event is corrupted (hand-edited) so its
        ``reservation_event_id`` no longer names the reservation that
        is STILL active for this candidate -- simulating, without a
        second full registration round-trip, a correction retired by a
        different reservation epoch than the one currently held. The
        withdrawal's every OTHER predicate (wake shape, lease shape, no
        review/verdict) passes; only the final reservation
        release/reinstate step refuses, and it must unwind the whole
        transaction.
        """

        repo_root, state_dir = configured_repo
        database = Database.open(state_dir / "state.db")  # noqa: F811
        try:
            correction_id = _fixture(database, repo_root)
            replacement_event_id = _register_replacement(
                database,
                repo_root,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                event_id="evt-stale",
            )
            lease_id = _sol_owned_lease(database, repo_root, REPLACEMENT_SHA)
            with database.transaction() as connection:
                connection.execute(
                    "UPDATE events SET payload_json = json_set(payload_json, "
                    "'$.reservation_event_id', 'forged-reservation-id') "
                    "WHERE event_type = ? AND aggregate_id = ?",
                    (CORRECTION_RESOLVED_EVENT, correction_id),
                )
        finally:
            database.close()

        _patch_candidate_probe(monkeypatch, _good_probe())

        database = Database.open(state_dir / "state.db")
        try:
            before = _all_snapshots(database)
        finally:
            database.close()

        result = invoke(
            [
                *base_arguments(configured_repo),
                "candidate-withdraw",
                "--project",
                PROJECT,
                "--issue",
                ISSUE_ID,
                "--event",
                replacement_event_id,
                "--sha",
                REPLACEMENT_SHA,
                "--lease",
                lease_id,
                "--writer-ref",
                "thread-x:1",
                "--writer-generation",
                "2",
                "--restored-head",
                PARENT_SHA,
                "--reason",
                "withdrawing",
                "--json",
            ]
        )
        assert result.exit_code == 1
        assert json.loads(result.stdout) == {
            "kind": "refused",
            "status": "refused",
            "reason_code": "correction_release_refused",
        }

        database = Database.open(state_dir / "state.db")
        try:
            after = _all_snapshots(database)
        finally:
            database.close()
        assert before == after


# ---------------------------------------------------------------------------
# 2. Pre-registration withdrawal.
# ---------------------------------------------------------------------------


def _reserve_and_write_manifest(
    database: Database,  # noqa: F811
    manifest_root,
    *,
    candidate_sha: str,
    correction_id: str,
    event_id: str,
):
    binding = prove_binding(
        database,
        issue_id=ISSUE_ID,
        branch=BRANCH,
        candidate_sha=candidate_sha,
        correction_id=correction_id,
    )
    assert binding is not None
    with database.transaction() as connection:
        reservation = reserve_correction_binding_in(
            connection,
            EventStore(database),
            binding=binding,
            candidate_sha=candidate_sha,
            replacement_event_id=event_id,
            now=NOW,
        )
    manifest_root.mkdir(parents=True, exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=reservation.replacement_event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha="2" * 40,
        branch=BRANCH,
        linear_issues=(ISSUE_ID,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "1 passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
        correction_binding=binding,
    )
    manifest_path = write_manifest(manifest_root, manifest, head_sha=candidate_sha)
    return reservation, manifest_path


def _withdrawn_receipt_count(database: Database) -> int:  # noqa: F811
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'candidate_reservation.withdrawn'"
        )
    )


def _cleaned_states(database: Database) -> list[str]:  # noqa: F811
    """Every ``candidate_reservation.manifest_cleaned`` state, in journal
    order -- one per converged withdrawal receipt."""

    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'candidate_reservation.manifest_cleaned' ORDER BY sequence"
    ).fetchall()
    return [str(json.loads(str(row["payload_json"]))["state"]) for row in rows]


def _manifest_for(event_id: str, *, candidate_sha: str, binding) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha="2" * 40,
        branch=BRANCH,
        linear_issues=(ISSUE_ID,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "1 passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
        correction_binding=binding,
    )


class TestPreRegistrationWithdrawal:
    def test_service_releases_without_touching_the_correction(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        manifest_root = tmp_path / "manifests"
        reservation, manifest_path = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-loser",
        )
        assert manifest_path.exists()
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)  # fable-owned
        lease_before = dict(
            database.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        )

        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        outcome = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="never should have submitted",
            manifest_root=manifest_root,
        )
        assert outcome.kind == "reservation_released"
        assert outcome.manifest_removed is True
        assert not manifest_path.exists()

        assert (
            active_correction_reservation_in(
                database, project_key=PROJECT, correction_id=correction_id
            )
            is None
        )
        correction_row = database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
        assert correction_row["state"] == "acknowledged"  # untouched: never resolved
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? "
                    "AND candidate_sha = ?",
                    (PROJECT, RACE_LOSER_SHA),
                )
            )
            == 0
        )
        lease_after = dict(
            database.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        )
        assert lease_after == lease_before

        # Replay: zero writes, but no longer a refusal -- the durable
        # ``candidate_reservation.withdrawn`` receipt from the call
        # above is recognized, and since the manifest is already gone
        # (removed by that first call), this replay's own cleanup finds
        # nothing left to do.
        before_replay = _all_snapshots(database)
        replay_outcome = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay",
            manifest_root=manifest_root,
        )
        assert replay_outcome.kind == "reservation_released"
        assert replay_outcome.replayed is True
        assert replay_outcome.event_id == reservation.replacement_event_id
        assert replay_outcome.candidate_sha == RACE_LOSER_SHA
        assert replay_outcome.lease_id == lease_id
        assert replay_outcome.manifest_removed is False
        # The first call's cleanup already journaled its terminal
        # ``manifest_cleaned`` receipt, so a replay has nothing left to
        # converge and writes nothing at all.
        assert replay_outcome.manifest_cleanup == "converged"
        assert replay_outcome.cleanup_pending == 0
        assert _all_snapshots(database) == before_replay

        # A competing candidate may now reserve at epoch 1.
        rival_binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_WINNER_SHA,
            correction_id=correction_id,
        )
        assert rival_binding is not None
        with database.transaction() as connection:
            rival_reservation = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=rival_binding,
                candidate_sha=RACE_WINNER_SHA,
                replacement_event_id="evt-winner",
                now=NOW,
            )
        assert rival_reservation.epoch == 1
        assert reservation.epoch == 0

    def test_cli_before_registration_releases_and_removes_the_manifest(
        self, configured_repo: tuple
    ) -> None:
        repo_root, state_dir = configured_repo
        manifest_root = state_dir / "manifests"
        database = Database.open(state_dir / "state.db")  # noqa: F811
        try:
            correction_id = _fixture(database, repo_root)
            _reservation, manifest_path = _reserve_and_write_manifest(
                database,
                manifest_root,
                candidate_sha=RACE_LOSER_SHA,
                correction_id=correction_id,
                event_id="evt-loser-cli",
            )
            lease_id = seed_worktree_lease(database, ISSUE_ID, repo_root)
        finally:
            database.close()
        assert manifest_path.exists()

        result = invoke(
            [
                *base_arguments(configured_repo),
                "candidate-withdraw",
                "--project",
                PROJECT,
                "--issue",
                ISSUE_ID,
                "--sha",
                RACE_LOSER_SHA,
                "--lease",
                lease_id,
                "--correction",
                correction_id,
                "--before-registration",
                "--reason",
                "withdrawing before any wake was registered",
                "--json",
            ]
        )
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["kind"] == "reservation_released"
        assert payload["manifest_removed"] is True
        assert not manifest_path.exists()

        database = Database.open(state_dir / "state.db")
        try:
            assert (
                active_correction_reservation_in(
                    database, project_key=PROJECT, correction_id=correction_id
                )
                is None
            )
        finally:
            database.close()


# ---------------------------------------------------------------------------
# 3. Refusals, each proven with a whole-database zero-write snapshot.
# ---------------------------------------------------------------------------


class TestPreRegistrationRefusals:
    def test_wake_registered_refuses_zero_writes(
        self, database: Database, repo  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        _register_replacement(
            database,
            repo,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            event_id="evt-replacement",
        )
        lease_id = _sol_owned_lease(database, repo, REPLACEMENT_SHA)

        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
            )
        assert refused.value.reason_code == "wake_registered"
        assert _all_snapshots(database) == before

    def test_lease_transferred_refuses_zero_writes(
        self, database: Database, repo  # noqa: F811
    ) -> None:
        """A sol-owned lease recording a DIFFERENT candidate's own
        submission -- custody belongs to someone else's -- is still
        refused ``lease_transferred``. A sol-owned lease recording THIS
        reservation's own candidate sha with no wake registered is,
        since this correction, the narrower supported custody-return
        path instead (see ``TestSolOwnedNoWakeCustodyReturn``)."""

        correction_id = _fixture(database, repo)
        binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=RACE_LOSER_SHA,
                replacement_event_id="evt-loser",
                now=NOW,
            )
        # Custody moved to sol (as a real submit would do) for a
        # DIFFERENT candidate's submission than the one this reservation
        # itself names, and no wake was ever registered for it.
        lease_id = _sol_owned_lease(database, repo, RACE_WINNER_SHA)

        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=RACE_LOSER_SHA,
                lease_id=lease_id,
                reason="oops",
            )
        assert refused.value.reason_code == "lease_transferred"
        assert _all_snapshots(database) == before

    def test_reservation_not_held_refuses_zero_writes(
        self, database: Database, repo  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)

        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=RACE_LOSER_SHA,  # never reserved anything
                lease_id=lease_id,
                reason="oops",
            )
        assert refused.value.reason_code == "reservation_not_held"
        assert _all_snapshots(database) == before

    def test_an_unrelated_issues_lease_never_releases_another_issues_reservation(
        self, database: Database, repo  # noqa: F811
    ) -> None:
        """Pre-submission critique on correction 87a3de02 P1: the
        reservation is keyed on the correction id alone, so the
        correction row itself must record the named project, issue and
        the lease's branch -- an ordinary fable-owned lease on an
        unrelated issue is no authority to release (or unlink the
        manifest of) another issue's reservation."""

        correction_id = _fixture(database, repo)
        binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-replacement",
                now=NOW,
            )
        seed_issue(database, "ENG-2", state="in_development")
        unrelated_lease_id = seed_worktree_lease(database, "ENG-2", repo)

        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id="ENG-2",
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=unrelated_lease_id,
                reason="wrong issue",
            )
        assert refused.value.reason_code == "correction_mismatch"
        assert _all_snapshots(database) == before
        reservation = active_correction_reservation_in(
            database, project_key=PROJECT, correction_id=correction_id
        )
        assert reservation is not None
        assert reservation.candidate_sha == REPLACEMENT_SHA


# ---------------------------------------------------------------------------
# 4. Post-commit manifest-cleanup convergence (INFRA-358 correction,
#    "the new pre-registration withdrawal" P1 Critical).
# ---------------------------------------------------------------------------


class TestPreRegistrationWithdrawalManifestCleanupConverges:
    def test_cli_unlink_failure_then_replay_recovers_and_frees_the_epoch(
        self, configured_repo: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_root, state_dir = configured_repo
        manifest_root = state_dir / "manifests"
        database = Database.open(state_dir / "state.db")  # noqa: F811
        try:
            correction_id = _fixture(database, repo_root)
            _reservation, manifest_path = _reserve_and_write_manifest(
                database,
                manifest_root,
                candidate_sha=RACE_LOSER_SHA,
                correction_id=correction_id,
                event_id="evt-unlink-fail",
            )
            lease_id = seed_worktree_lease(database, ISSUE_ID, repo_root)
        finally:
            database.close()
        assert manifest_path.exists()

        arguments = [
            *base_arguments(configured_repo),
            "candidate-withdraw",
            "--project",
            PROJECT,
            "--issue",
            ISSUE_ID,
            "--sha",
            RACE_LOSER_SHA,
            "--lease",
            lease_id,
            "--correction",
            correction_id,
            "--before-registration",
            "--reason",
            "unlink failed once",
            "--json",
        ]

        real_unlink = Path.unlink
        calls = {"n": 0}

        def _flaky_unlink(self: Path, *args: object, **kwargs: object) -> None:
            if self == manifest_path and calls["n"] == 0:
                calls["n"] += 1
                raise OSError("simulated unlink failure")
            return real_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", _flaky_unlink)

        first = invoke(arguments)
        assert first.exit_code == 0
        first_payload = json.loads(first.stdout)
        assert first_payload["kind"] == "reservation_released"
        assert first_payload["manifest_removed"] is False
        assert first_payload["manifest_cleanup"] == "retry"
        assert "replayed" not in first_payload
        assert manifest_path.exists()

        database = Database.open(state_dir / "state.db")
        try:
            withdrawn_events = database.execute(
                "SELECT 1 FROM events WHERE event_type = "
                "'candidate_reservation.withdrawn'"
            ).fetchall()
            released_events = database.execute(
                "SELECT 1 FROM events WHERE event_type = ?",
                (CORRECTION_RESERVATION_RELEASED_EVENT,),
            ).fetchall()
        finally:
            database.close()
        assert len(withdrawn_events) == 1
        assert len(released_events) == 1

        monkeypatch.setattr(Path, "unlink", real_unlink)

        database = Database.open(state_dir / "state.db")
        try:
            before_snapshot = _all_snapshots(database)
        finally:
            database.close()

        second = invoke(arguments)
        assert second.exit_code == 0
        second_payload = json.loads(second.stdout)
        assert second_payload["kind"] == "reservation_released"
        assert second_payload["event_id"] == first_payload["event_id"]
        assert second_payload["candidate_sha"] == RACE_LOSER_SHA
        assert second_payload["lease_id"] == lease_id
        assert second_payload["replayed"] is True
        assert second_payload["manifest_removed"] is True
        assert second_payload["manifest_cleanup"] == "removed"
        assert not manifest_path.exists()

        database = Database.open(state_dir / "state.db")
        try:
            after_snapshot = _all_snapshots(database)
        finally:
            database.close()
        # The replay's ONLY durable effect is the terminal cleanup
        # receipt for the exact withdrawal receipt it converged: one
        # ``candidate_reservation.manifest_cleaned`` row, state
        # ``removed``, correlated to that receipt -- and no second
        # withdrawal or release event.
        new_events = after_snapshot["events"][len(before_snapshot["events"]):]
        assert [e["event_type"] for e in new_events] == [
            "candidate_reservation.manifest_cleaned"
        ]
        cleaned = json.loads(str(new_events[0]["payload_json"]))
        assert cleaned["state"] == "removed"
        assert cleaned["replacement_event_id"] == first_payload["event_id"]
        assert cleaned["manifest_digest"]
        withdrawn_receipts = [
            e
            for e in after_snapshot["events"]
            if e["event_type"] == "candidate_reservation.withdrawn"
        ]
        assert len(withdrawn_receipts) == 1
        assert new_events[0]["correlation_id"] == withdrawn_receipts[0]["event_id"]
        assert {
            k: v for k, v in after_snapshot.items() if k != "events"
        } == {k: v for k, v in before_snapshot.items() if k != "events"}

        # A DIFFERENT replacement may now reserve at epoch 1.
        database = Database.open(state_dir / "state.db")
        try:
            rival_binding = prove_binding(
                database,
                issue_id=ISSUE_ID,
                branch=BRANCH,
                candidate_sha=RACE_WINNER_SHA,
                correction_id=correction_id,
            )
            assert rival_binding is not None
            with database.transaction() as connection:
                rival_reservation = reserve_correction_binding_in(
                    connection,
                    EventStore(database),
                    binding=rival_binding,
                    candidate_sha=RACE_WINNER_SHA,
                    replacement_event_id="evt-rival",
                    now=NOW,
                )
            assert rival_reservation.epoch == 1
        finally:
            database.close()

    def test_replay_never_removes_a_re_reserved_or_foreign_manifest(
        self, database: Database, repo, tmp_path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        manifest_root = tmp_path / "manifests"
        reservation, manifest_path = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-race",
        )
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )

        real_unlink = Path.unlink

        def _fail_once(self: Path, *args: object, **kwargs: object) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(Path, "unlink", _fail_once)
        outcome = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="unlink fails once",
            manifest_root=manifest_root,
        )
        assert outcome.manifest_cleanup == "retry"
        assert manifest_path.exists()
        monkeypatch.setattr(Path, "unlink", real_unlink)

        # The SAME candidate sha re-reserves the SAME correction at
        # epoch 1, reusing the SAME replacement event id explicitly (a
        # fixed clock could genuinely reproduce it) -- the pre-existing,
        # never-removed manifest file is byte-identical to what this
        # new epoch would itself write.
        rebinding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
        )
        assert rebinding is not None
        with database.transaction() as connection:
            re_reservation = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=rebinding,
                candidate_sha=RACE_LOSER_SHA,
                replacement_event_id=reservation.replacement_event_id,
                now=NOW,
            )
        assert re_reservation.epoch == 1
        assert re_reservation.replacement_event_id == reservation.replacement_event_id

        # The live epoch decides: the re-reserved candidate is still
        # withdrawable. The same call is now a FRESH withdrawal of
        # epoch 1 -- never a silent replay of the epoch-0 receipt that
        # would leave the new reservation stranded -- so it journals a
        # second receipt, advances the epoch again and, only because
        # that release is what makes the file this withdrawn epoch's
        # own orphan, removes the manifest.
        receipts_before = _withdrawn_receipt_count(database)
        fresh_outcome = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="withdraw the re-reserved epoch",
            manifest_root=manifest_root,
        )
        assert fresh_outcome.replayed is None
        # Both receipts converge in this one call, oldest first: the
        # epoch-0 receipt (whose unlink once failed) removes the exact
        # snapshot it recorded, and the epoch-1 receipt then finds the
        # path already absent. Nothing is left pending.
        assert fresh_outcome.manifest_removed is True
        assert fresh_outcome.manifest_cleanup == "already_absent"
        assert fresh_outcome.cleanup_pending == 0
        assert not manifest_path.exists()
        assert _withdrawn_receipt_count(database) == receipts_before + 1
        assert _cleaned_states(database) == ["removed", "already_absent"]
        assert (
            active_correction_reservation_in(
                database, project_key=PROJECT, correction_id=correction_id
            )
            is None
        )
        assert (
            correction_reservation_epoch_in(
                database, project_key=PROJECT, correction_id=correction_id
            )
            == 2
        )

        # The race the correction names: a LATER epoch -- here a
        # different replacement candidate -- reserves the correction
        # reusing the SAME replacement event id (a fixed clock can
        # reproduce it), so a file at that path is now the live
        # candidate's publication. The withdrawn candidate's replay
        # (no active reservation names it, a receipt does) must
        # converge with zero writes and NEVER unlink that file.
        rival_binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_WINNER_SHA,
            correction_id=correction_id,
        )
        assert rival_binding is not None
        with database.transaction() as connection:
            rival = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=rival_binding,
                candidate_sha=RACE_WINNER_SHA,
                replacement_event_id=reservation.replacement_event_id,
                now=NOW,
            )
        assert rival.epoch == 2
        write_manifest(
            manifest_root,
            _manifest_for(
                reservation.replacement_event_id,
                candidate_sha=RACE_LOSER_SHA,
                binding=rebinding,
            ),
            head_sha=RACE_LOSER_SHA,
        )
        assert manifest_path.exists()
        before_live = _all_snapshots(database)
        live_replay = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay against a live later epoch",
            manifest_root=manifest_root,
        )
        assert live_replay.replayed is True
        assert live_replay.manifest_removed is False
        # Both of this candidate's receipts already converged (removed,
        # then already_absent), so the replay has nothing pending and
        # writes nothing; the later epoch's file at the same path is
        # never touched.
        assert live_replay.manifest_cleanup == "converged"
        assert manifest_path.exists()
        assert _all_snapshots(database) == before_live

        # Foreign-manifest variant: the file at the SAME path is
        # replaced by a manifest whose sealed binding names a DIFFERENT
        # correction id entirely -- it must never be treated as this
        # withdrawal's own orphan.
        other_correction_id = return_correction(
            database, ISSUE_ID, reviewed_sha=SECOND_PARENT_SHA
        )
        foreign_binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=other_correction_id,
        )
        assert foreign_binding is not None
        manifest_path.unlink()
        foreign_manifest = CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id=reservation.replacement_event_id,
            status="FABLE_READY",
            candidate_sha=REPLACEMENT_SHA,
            base_sha="2" * 40,
            branch=BRANCH,
            linear_issues=(ISSUE_ID,),
            changed_files=("src/app.py",),
            verification=(("uv run pytest -q", "1 passed"),),
            blockers=(),
            created_at=NOW.isoformat(),
            correction_binding=foreign_binding,
        )
        write_manifest(manifest_root, foreign_manifest, head_sha=REPLACEMENT_SHA)
        assert manifest_path.exists()

        before_foreign = _all_snapshots(database)
        foreign_replay_outcome = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay again",
            manifest_root=manifest_root,
        )
        assert foreign_replay_outcome.replayed is True
        assert foreign_replay_outcome.manifest_removed is False
        # Every receipt of this candidate is already converged, so the
        # replay never touches the foreign file and writes nothing.
        assert foreign_replay_outcome.manifest_cleanup == "converged"
        assert manifest_path.exists()
        assert _all_snapshots(database) == before_foreign

        # An UNPARSEABLE file at the same path is a permanent condition,
        # not a transient one: no replay can ever prove it is this
        # withdrawal's own manifest, so it is retained (never reported
        # as a retryable cleanup that would loop forever) and nothing is
        # written.
        manifest_path.unlink()
        manifest_path.write_text("{not valid json")
        before_broken = _all_snapshots(database)
        broken_replay = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay against an unparseable file",
            manifest_root=manifest_root,
        )
        assert broken_replay.replayed is True
        assert broken_replay.manifest_removed is False
        assert broken_replay.manifest_cleanup == "converged"
        assert manifest_path.exists()
        assert _all_snapshots(database) == before_broken


    def test_two_connections_race_cleanup_against_the_next_epoch(
        self, database: Database, repo, tmp_path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        """Correction 07d8cd8b: the final delete is totally ordered
        against a later reservation. Two real connections; a barrier
        placed AFTER cleanup's liveness/identity proofs and BEFORE its
        unlink (``_cleanup_barrier``), while the cleanup transaction
        holds the write lock; the other connection then reserves the
        next epoch for the SAME candidate under the SAME fixed-clock
        replacement event id and publishes its manifest. The result can
        never be an active later reservation with a missing manifest:
        the later reservation's ``BEGIN IMMEDIATE`` waits for the
        cleanup to commit, and the file it then writes is its own."""

        import threading

        correction_id = _fixture(database, repo)
        manifest_root = tmp_path / "manifests"
        reservation, manifest_path = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-race",
        )
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        real_unlink = Path.unlink

        def _fail_once(self: Path, *args: object, **kwargs: object) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(Path, "unlink", _fail_once)
        first = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="unlink fails once",
            manifest_root=manifest_root,
        )
        assert first.manifest_cleanup == "retry"
        assert first.cleanup_pending == 1
        assert manifest_path.exists()
        monkeypatch.setattr(Path, "unlink", real_unlink)
        rebinding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
        )
        assert rebinding is not None

        barrier = threading.Barrier(2, timeout=30)
        service._cleanup_barrier = barrier.wait
        rival_result: dict[str, object] = {}
        errors: list[BaseException] = []

        def _later_epoch() -> None:
            # Its OWN handle on the same file: the reservation's BEGIN
            # IMMEDIATE must wait behind the cleanup's write lock.
            other = Database.open(tmp_path / "state.db")
            try:
                barrier.wait()
                with other.transaction() as connection:
                    later = reserve_correction_binding_in(
                        connection,
                        EventStore(other),
                        binding=rebinding,
                        candidate_sha=RACE_LOSER_SHA,
                        replacement_event_id=reservation.replacement_event_id,
                        now=NOW,
                    )
                rival_result["epoch"] = later.epoch
                # The later epoch publishes at the very same path.
                write_manifest(
                    manifest_root,
                    _manifest_for(
                        reservation.replacement_event_id,
                        candidate_sha=RACE_LOSER_SHA,
                        binding=rebinding,
                    ),
                    head_sha=RACE_LOSER_SHA,
                )
            except BaseException as error:  # surfaced below
                errors.append(error)
            finally:
                other.close()

        thread = threading.Thread(target=_later_epoch)
        thread.start()
        replay = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay racing the next epoch",
            manifest_root=manifest_root,
        )
        thread.join(timeout=30)
        service._cleanup_barrier = None
        assert errors == [], errors
        assert replay.replayed is True
        # The cleanup held the lock through its delete: it removed the
        # exact epoch-0 orphan, and ONLY THEN could the later epoch
        # reserve and publish its own manifest at the same path.
        assert replay.manifest_cleanup == "removed"
        assert rival_result["epoch"] == 1
        later_reservation = active_correction_reservation_in(
            database, project_key=PROJECT, correction_id=correction_id
        )
        assert later_reservation is not None
        assert later_reservation.candidate_sha == RACE_LOSER_SHA
        assert later_reservation.replacement_event_id == (
            reservation.replacement_event_id
        )
        assert manifest_path.exists()
        assert _cleaned_states(database) == ["removed"]
        assert _withdrawn_receipt_count(database) == 1
        # And a further replay now retains the later epoch's live file.
        again = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="withdraw the later epoch too",
            manifest_root=manifest_root,
        )
        # This is a FRESH withdrawal of the live epoch 1 (it is active
        # for this candidate), so its manifest is legitimately removed
        # by its own receipt; the epoch-0 receipt stays converged.
        assert again.replayed is None
        assert _cleaned_states(database) == ["removed", "removed"]
        assert not manifest_path.exists()

    def test_replay_converges_an_older_orphan_shadowed_by_a_newer_receipt(
        self, database: Database, repo, tmp_path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        """Correction 07d8cd8b: epoch-0 cleanup fails; the same
        candidate and lease then withdraw a later epoch under a
        DIFFERENT replacement event and clean it successfully. A replay
        must still find and remove the epoch-0 orphan: every receipt
        converges exactly once, with no duplicated withdrawal or release
        event."""

        correction_id = _fixture(database, repo)
        manifest_root = tmp_path / "manifests"
        reservation0, manifest0 = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-epoch-0",
        )
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        real_unlink = Path.unlink

        def _fail_once(self: Path, *args: object, **kwargs: object) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(Path, "unlink", _fail_once)
        first = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="epoch 0 unlink fails",
            manifest_root=manifest_root,
        )
        assert first.manifest_cleanup == "retry"
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert manifest0.exists()

        # Epoch 1: a DIFFERENT replacement event for the same candidate,
        # withdrawn and cleaned successfully. Its own receipt converges;
        # the epoch-0 receipt is still pending underneath it.
        reservation1, manifest1 = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-epoch-1",
        )
        assert reservation1.epoch == 1
        assert reservation1.replacement_event_id != reservation0.replacement_event_id
        second = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="withdraw epoch 1",
            manifest_root=manifest_root,
        )
        assert second.replayed is None
        assert second.manifest_removed is True
        assert not manifest1.exists()
        # The epoch-0 orphan was addressed by the SAME call (oldest
        # receipt first) -- but prove the shadowing case explicitly by
        # re-orphaning it: restore the exact epoch-0 snapshot and replay.
        assert not manifest0.exists()
        assert _cleaned_states(database) == ["removed", "removed"]

        # Now the harder shape the correction reproduced: make the
        # epoch-0 cleanup fail AGAIN while a newer receipt exists, then
        # replay -- the newer receipt must not shadow the older orphan.
        _reservation2, manifest2 = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-epoch-2",
        )
        monkeypatch.setattr(Path, "unlink", _fail_once)
        third = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="epoch 2 unlink fails",
            manifest_root=manifest_root,
        )
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert third.manifest_cleanup == "retry"
        assert manifest2.exists()
        _reservation3, manifest3 = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-epoch-3",
        )
        # Withdraw epoch 3 with its OWN unlink succeeding but epoch 2's
        # still failing: only epoch 2 stays pending.
        original_unlink = Path.unlink

        def _fail_epoch_2_only(self: Path, *args: object, **kwargs: object) -> None:
            if self.name == "evt-epoch-2.json":
                raise OSError("epoch 2 still unremovable")
            original_unlink(self, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", _fail_epoch_2_only)
        fourth = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="withdraw epoch 3",
            manifest_root=manifest_root,
        )
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert fourth.manifest_cleanup == "retry"
        assert fourth.cleanup_pending == 1
        assert manifest2.exists()
        assert not manifest3.exists()
        receipts_before = _withdrawn_receipt_count(database)
        releases_before = int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (CORRECTION_RESERVATION_RELEASED_EVENT,),
            )
        )
        # Replay: no reservation is active, the newest receipt (epoch 3)
        # is already converged, and the older epoch-2 orphan is still
        # addressed and removed.
        replay = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay recovers the older orphan",
            manifest_root=manifest_root,
        )
        assert replay.replayed is True
        assert replay.manifest_removed is True
        assert replay.manifest_cleanup == "removed"
        assert replay.cleanup_pending == 0
        assert not manifest2.exists()
        assert _withdrawn_receipt_count(database) == receipts_before
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = ?",
                    (CORRECTION_RESERVATION_RELEASED_EVENT,),
                )
            )
            == releases_before
        )
        # Exactly one terminal cleanup receipt per withdrawal receipt.
        assert len(_cleaned_states(database)) == receipts_before
        cleaned_for = database.execute(
            "SELECT correlation_id FROM events WHERE event_type = "
            "'candidate_reservation.manifest_cleaned'"
        ).fetchall()
        assert len({str(r["correlation_id"]) for r in cleaned_for}) == receipts_before

    def test_cleanup_retains_on_every_independent_identity_mismatch(
        self, database: Database, repo, tmp_path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
    ) -> None:
        """Correction 07d8cd8b: deletion is bound to the COMPLETE
        recorded snapshot. For an otherwise matching manifest, each of
        branch, reviewedSha, payloadSha256, manifest branch, manifest
        issue identity, and the reservation event is changed
        independently; every mismatch is the typed retained outcome
        with the file untouched, and only the exact recorded snapshot
        is finally removed."""

        correction_id = _fixture(database, repo)
        manifest_root = tmp_path / "manifests"
        reservation, manifest_path = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
            event_id="evt-identity",
        )
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        real_unlink = Path.unlink

        def _fail_once(self: Path, *args: object, **kwargs: object) -> None:
            raise OSError("simulated unlink failure")

        monkeypatch.setattr(Path, "unlink", _fail_once)
        first = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="unlink fails once",
            manifest_root=manifest_root,
        )
        monkeypatch.setattr(Path, "unlink", real_unlink)
        assert first.manifest_cleanup == "retry"
        receipt = json.loads(
            str(
                database.execute(
                    "SELECT payload_json FROM events WHERE event_type = "
                    "'candidate_reservation.withdrawn' ORDER BY sequence DESC"
                ).fetchone()["payload_json"]
            )
        )
        # The receipt recorded the complete identity.
        assert receipt["branch"] == BRANCH
        assert receipt["reviewed_sha"] == binding["reviewedSha"]
        assert receipt["payload_sha256"] == binding["payloadSha256"]
        assert receipt["manifest_digest"]
        assert receipt["reservation_event_id"] == reservation.event_id
        assert receipt["epoch"] == 0
        exact = _manifest_for(
            reservation.replacement_event_id,
            candidate_sha=RACE_LOSER_SHA,
            binding=binding,
        )

        def _replay() -> object:
            return service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=RACE_LOSER_SHA,
                lease_id=lease_id,
                reason="replay",
                manifest_root=manifest_root,
            )

        import dataclasses

        variants: list[tuple[str, CandidateManifest]] = [
            ("binding branch", dataclasses.replace(
                exact, correction_binding={**binding, "branch": "feature/other"}
            )),
            ("binding reviewedSha", dataclasses.replace(
                exact, correction_binding={**binding, "reviewedSha": "9" * 40}
            )),
            ("binding payloadSha256", dataclasses.replace(
                exact,
                correction_binding={**binding, "payloadSha256": "8" * 64},
            )),
            ("manifest branch", dataclasses.replace(exact, branch="feature/other")),
            ("manifest issue", dataclasses.replace(exact, linear_issues=("ENG-2",))),
        ]
        for label, variant in variants:
            manifest_path.unlink()
            write_manifest(manifest_root, variant, head_sha=RACE_LOSER_SHA)
            before = _all_snapshots(database)
            outcome = _replay()
            assert outcome.replayed is True, label
            assert outcome.manifest_removed is False, label
            # Any divergence from the recorded snapshot is a different
            # content digest, hence the typed retained outcome -- and it
            # is journaled as such exactly once per receipt, so a second
            # replay writes nothing more.
            assert outcome.manifest_cleanup == "retained_foreign", label
            assert manifest_path.exists(), label
            after = _all_snapshots(database)
            new_events = after["events"][len(before["events"]):]
            assert [e["event_type"] for e in new_events] == [
                "candidate_reservation.manifest_cleaned"
            ], label
            # Reset the terminal receipt so the next variant is judged
            # afresh through the same entry point (a real operator
            # would file a new withdrawal; here the receipt row is
            # removed only to reuse one fixture across variants).
            database.execute(
                "DELETE FROM events WHERE event_id = ?",
                (new_events[0]["event_id"],),
            )

        # Reservation event / epoch mismatch: the receipt is re-proven
        # against the ``lead_correction.reserved`` row it claims to have
        # released. A receipt naming a reservation event that does not
        # exist, or an epoch that reservation never had, can never
        # authorize a delete -- typed retained, file untouched.
        manifest_path.unlink()
        write_manifest(manifest_root, exact, head_sha=RACE_LOSER_SHA)
        receipt_row = database.execute(
            "SELECT event_id FROM events WHERE event_type = "
            "'candidate_reservation.withdrawn' ORDER BY sequence DESC"
        ).fetchone()
        for label, forged in (
            ("reservation event", {**receipt, "reservation_event_id": "no-such"}),
            ("epoch", {**receipt, "epoch": 7}),
        ):
            database.execute(
                "UPDATE events SET payload_json = ? WHERE event_id = ?",
                (json.dumps(forged), str(receipt_row["event_id"])),
            )
            before = _all_snapshots(database)
            outcome = _replay()
            assert outcome.replayed is True, label
            assert outcome.manifest_removed is False, label
            assert outcome.manifest_cleanup == "retained_foreign", label
            assert manifest_path.exists(), label
            after = _all_snapshots(database)
            new_events = after["events"][len(before["events"]):]
            assert [e["event_type"] for e in new_events] == [
                "candidate_reservation.manifest_cleaned"
            ], label
            database.execute(
                "DELETE FROM events WHERE event_id = ?",
                (new_events[0]["event_id"],),
            )
        database.execute(
            "UPDATE events SET payload_json = ? WHERE event_id = ?",
            (json.dumps(receipt), str(receipt_row["event_id"])),
        )

        # Only the EXACT recorded snapshot is removed.
        outcome = _replay()
        assert outcome.replayed is True
        assert outcome.manifest_removed is True
        assert not manifest_path.exists()
        assert "removed" in _cleaned_states(database)


    def test_an_emitter_in_flight_across_the_withdrawal_leaves_no_orphan(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Correction 07d8cd8b (late publication): the withdrawal lands
        between the emitter's reservation and its manifest write. The
        emitter's post-manifest reservation re-proof removes the file
        it just wrote and refuses typed, so nothing -- no manifest, no
        provenance, no custody transfer, no wake -- is left behind, and
        the withdrawal's own receipt (which saw no manifest) stays
        converged."""

        from hermes_orchestrator.emission import EmissionBlocked
        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in as _active,
        )

        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        manifest_root = tmp_path / "manifests"
        manifest_root.mkdir(parents=True, exist_ok=True)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        candidate_sha = REPLACEMENT_SHA
        git = FakeGitRunner(
            responses={
                ("status", "--porcelain"): "",
                ("rev-parse", "HEAD"): candidate_sha + "\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): BRANCH + "\n",
                ("fetch", "--", "origin", "main"): "",
                ("fetch", "--", "origin", BRANCH): "",
                ("rev-parse", f"origin/{BRANCH}"): candidate_sha + "\n",
                ("merge-base", "HEAD", "origin/main"): BASE + "\n",
                ("diff", "--name-only", BASE, candidate_sha): "src/app.py\n",
                (
                    "rev-parse",
                    "--path-format=absolute",
                    "--show-toplevel",
                ): str(repo) + "\n",
            }
        )

        def prove(project_key, issue_id, lane, head, cid):
            def is_ancestor(commit: str, descendant: str) -> bool:
                return descendant in ANCESTRY.get(commit, set())

            with database.transaction() as connection:
                return prove_correction_binding(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    branch=lane,
                    candidate_sha=head,
                    correction_id=cid,
                    is_ancestor=is_ancestor,
                )

        withdrawn: dict[str, object] = {}

        def reserve(binding, head, replacement_event_id):
            with database.transaction() as connection:
                reservation = reserve_correction_binding_in(
                    connection,
                    EventStore(database),
                    binding=binding,
                    candidate_sha=head,
                    replacement_event_id=replacement_event_id,
                    now=NOW,
                )
            # The interleaving under test: the withdrawal commits right
            # after the reservation, before the emitter writes its file.
            withdrawn["outcome"] = service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=head,
                lease_id=lease_id,
                reason="withdrawn mid-submission",
                manifest_root=manifest_root,
            )
            return reservation.replacement_event_id

        def held(binding, head, replacement_event_id) -> bool:
            current = _active(
                database, project_key=PROJECT, correction_id=correction_id
            )
            return (
                current is not None
                and current.candidate_sha == head
                and current.replacement_event_id == replacement_event_id
            )

        emitter = CandidateEmitter(
            projects={
                PROJECT: ProjectConfig(
                    linear_team="infrastructure",
                    repo_path=repo,
                    integration_branch="main",
                    github_repo="j-paterson/demo",
                )
            },
            git=git,
            manifest_root=manifest_root,
            delivery=_RaisingDeliverer(),
            now=lambda: NOW,
            lease_transfer=WorktreeLeases(database, EventStore(database)),
            reviewer_ref=lambda project_key: _SOL_CUSTODY_WRITER_REF,
            correction_binding=prove,
            reserve_correction=reserve,
            reservation_held=held,
            withdrawn_cleanup=lambda binding, head, event_id: (
                service.converge_withdrawn_manifest(
                    project_key=PROJECT,
                    correction_id=correction_id,
                    candidate_sha=head,
                    replacement_event_id=event_id,
                    manifest_root=manifest_root,
                )
            ),
        )
        resolved_lane = ResolvedLane(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            lease_id=lease_id,
            path=repo,
            branch=BRANCH,
            expected_head=candidate_sha,
        )
        with pytest.raises(EmissionBlocked, match="withdrawn during submission"):
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    ISSUE_ID,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=resolved_lane,
                )
            )
        outcome = withdrawn["outcome"]
        assert outcome.kind == "reservation_released"
        assert outcome.manifest_cleanup == "already_absent"
        assert outcome.cleanup_pending == 0
        # Nothing left behind: the late-written manifest was converged
        # by the withdrawal's OWN receipt through the lock-ordered
        # cleanup (never an emitter unlink), lease still fable-owned, no
        # wake, reservation released, correction still acknowledged.
        assert list(manifest_root.iterdir()) == []
        assert _cleaned_states(database) == ["already_absent", "removed"]
        lease_row = database.execute(
            "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
            "WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        assert lease_row["writer_role"] == "builder"
        assert lease_row["submitted_candidate_sha"] is None
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ?",
                    (PROJECT,),
                )
            )
            == 1  # the parent's own wake from the fixture only
        )
        assert (
            _active(database, project_key=PROJECT, correction_id=correction_id)
            is None
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "acknowledged"
        )
        # And a fresh submission may reserve again at epoch 1.
        rebinding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=candidate_sha,
            correction_id=correction_id,
        )
        assert rebinding is not None
        with database.transaction() as connection:
            again = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=rebinding,
                candidate_sha=candidate_sha,
                replacement_event_id="evt-again",
                now=NOW,
            )
        assert again.epoch == 1

    def test_a_stale_reservation_read_never_deletes_the_next_epochs_live_manifest(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Merger finding on 2e1de25 (deterministic reproducer): the
        emitter's reservation re-proof reads "withdrawn", and BEFORE it
        returns, epoch 1 for the SAME candidate and SAME replacement
        event reserves -- the file on disk is now that epoch's live
        manifest. The emitter must never delete it on its stale read:
        the delegated cleanup re-reads liveness under the write lock,
        sees the epoch-1 reservation naming this event, and retains the
        file as live. Epoch identity is preserved throughout."""

        from hermes_orchestrator.emission import EmissionBlocked
        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in as _active,
        )

        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        manifest_root = tmp_path / "manifests"
        manifest_root.mkdir(parents=True, exist_ok=True)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        candidate_sha = REPLACEMENT_SHA
        git = FakeGitRunner(
            responses={
                ("status", "--porcelain"): "",
                ("rev-parse", "HEAD"): candidate_sha + "\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): BRANCH + "\n",
                ("fetch", "--", "origin", "main"): "",
                ("fetch", "--", "origin", BRANCH): "",
                ("rev-parse", f"origin/{BRANCH}"): candidate_sha + "\n",
                ("merge-base", "HEAD", "origin/main"): BASE + "\n",
                ("diff", "--name-only", BASE, candidate_sha): "src/app.py\n",
                (
                    "rev-parse",
                    "--path-format=absolute",
                    "--show-toplevel",
                ): str(repo) + "\n",
            }
        )
        bindings: dict[str, object] = {}

        def prove(project_key, issue_id, lane, head, cid):
            def is_ancestor(commit: str, descendant: str) -> bool:
                return descendant in ANCESTRY.get(commit, set())

            with database.transaction() as connection:
                binding = prove_correction_binding(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    branch=lane,
                    candidate_sha=head,
                    correction_id=cid,
                    is_ancestor=is_ancestor,
                )
            bindings["proved"] = binding
            return binding

        def reserve(binding, head, replacement_event_id):
            with database.transaction() as connection:
                reservation = reserve_correction_binding_in(
                    connection,
                    EventStore(database),
                    binding=binding,
                    candidate_sha=head,
                    replacement_event_id=replacement_event_id,
                    now=NOW,
                )
            # The withdrawal lands right after the reservation.
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=head,
                lease_id=lease_id,
                reason="withdrawn mid-submission",
                manifest_root=manifest_root,
            )
            return reservation.replacement_event_id

        def held(binding, head, replacement_event_id) -> bool:
            current = _active(
                database, project_key=PROJECT, correction_id=correction_id
            )
            was_held = (
                current is not None
                and current.candidate_sha == head
                and current.replacement_event_id == replacement_event_id
            )
            assert not was_held
            # The race: epoch 1 for the SAME candidate and event reserves
            # after the stale read and before it is acted upon. The file
            # the emitter just wrote is now epoch 1's live manifest.
            with database.transaction() as connection:
                later = reserve_correction_binding_in(
                    connection,
                    EventStore(database),
                    binding=binding,
                    candidate_sha=head,
                    replacement_event_id=replacement_event_id,
                    now=NOW,
                )
            assert later.epoch == 1
            return was_held

        emitter = CandidateEmitter(
            projects={
                PROJECT: ProjectConfig(
                    linear_team="infrastructure",
                    repo_path=repo,
                    integration_branch="main",
                    github_repo="j-paterson/demo",
                )
            },
            git=git,
            manifest_root=manifest_root,
            delivery=_RaisingDeliverer(),
            now=lambda: NOW,
            lease_transfer=WorktreeLeases(database, EventStore(database)),
            reviewer_ref=lambda project_key: _SOL_CUSTODY_WRITER_REF,
            correction_binding=prove,
            reserve_correction=reserve,
            reservation_held=held,
            withdrawn_cleanup=lambda binding, head, event_id: (
                service.converge_withdrawn_manifest(
                    project_key=PROJECT,
                    correction_id=correction_id,
                    candidate_sha=head,
                    replacement_event_id=event_id,
                    manifest_root=manifest_root,
                )
            ),
        )
        resolved_lane = ResolvedLane(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            lease_id=lease_id,
            path=repo,
            branch=BRANCH,
            expected_head=candidate_sha,
        )
        with pytest.raises(EmissionBlocked, match="withdrawn during submission"):
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    ISSUE_ID,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=resolved_lane,
                )
            )
        live = _active(database, project_key=PROJECT, correction_id=correction_id)
        assert live is not None and live.epoch == 1
        assert live.candidate_sha == candidate_sha
        live_path = manifest_root / f"{live.replacement_event_id}.json"
        assert live_path.exists(), "live epoch-1 manifest deleted by a stale read"
        # The epoch-0 receipt converged as retained_live (never removed);
        # no wake, lease still fable-owned, the epoch-1 reservation intact.
        assert _cleaned_states(database) == ["already_absent", "retained_live"]
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? "
                    "AND candidate_sha = ?",
                    (PROJECT, candidate_sha),
                )
            )
            == 0
        )
        lease_row = database.execute(
            "SELECT writer_role FROM worktree_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        assert lease_row["writer_role"] == "builder"
        # Epoch 1's own withdrawal later removes its manifest through
        # its own receipt, with epoch identity intact.
        later = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=candidate_sha,
            lease_id=lease_id,
            reason="withdraw epoch 1",
            manifest_root=manifest_root,
        )
        assert later.replayed is None
        assert later.manifest_removed is True
        assert not live_path.exists()
        receipts = database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'candidate_reservation.withdrawn' ORDER BY sequence"
        ).fetchall()
        assert [json.loads(str(r["payload_json"]))["epoch"] for r in receipts] == [0, 1]

    def _true_then_withdraw_emitter(
        self,
        database: Database,  # noqa: F811
        repo,  # noqa: F811
        manifest_root,
        *,
        correction_id: str,
        lease_id: str,
        service: CandidateWithdrawal,
        after_true,
        provenance_store: RolePackageStore | None = None,
        implementer_seat=None,
        attribution_context=None,
        lease_transfer=None,
    ):
        """The Merger's true -> continue interleaving, with the production
        wiring shape: real reservation/withdrawal/lease-transfer code,
        fake git and deliverer only. ``reservation_held`` computes TRUE
        and then runs ``after_true`` (the withdrawal, optionally followed
        by a re-reservation) before returning, exactly as the reproducer
        does; ``reservation_held_in`` is the merge_flow prover bound to
        the originating reservation event; ``reserve_correction`` returns
        the whole reservation as production does."""

        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in as _active,
        )

        candidate_sha = REPLACEMENT_SHA
        git = FakeGitRunner(
            responses={
                ("status", "--porcelain"): "",
                ("rev-parse", "HEAD"): candidate_sha + "\n",
                ("rev-parse", "--abbrev-ref", "HEAD"): BRANCH + "\n",
                ("fetch", "--", "origin", "main"): "",
                ("fetch", "--", "origin", BRANCH): "",
                ("rev-parse", f"origin/{BRANCH}"): candidate_sha + "\n",
                ("merge-base", "HEAD", "origin/main"): BASE + "\n",
                ("diff", "--name-only", BASE, candidate_sha): "src/app.py\n",
                (
                    "rev-parse",
                    "--path-format=absolute",
                    "--show-toplevel",
                ): str(repo) + "\n",
            }
        )
        saved: dict[str, object] = {"reads": [], "guard_connections": []}

        def prove(project_key, issue_id, lane, head, cid):
            def is_ancestor(commit: str, descendant: str) -> bool:
                return descendant in ANCESTRY.get(commit, set())

            with database.transaction() as connection:
                return prove_correction_binding(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    branch=lane,
                    candidate_sha=head,
                    correction_id=cid,
                    is_ancestor=is_ancestor,
                )

        def reserve(binding, head, replacement_event_id):
            with database.transaction() as connection:
                reservation = reserve_correction_binding_in(
                    connection,
                    EventStore(database),
                    binding=binding,
                    candidate_sha=head,
                    replacement_event_id=replacement_event_id,
                    now=NOW,
                )
            saved["reservation"] = reservation
            return reservation  # the whole reservation, as merge_flow does

        def held(binding, head, replacement_event_id) -> bool:
            current = _active(
                database, project_key=PROJECT, correction_id=correction_id
            )
            observed = (
                current is not None
                and current.candidate_sha == head
                and current.replacement_event_id == replacement_event_id
            )
            saved["reads"].append(observed)  # type: ignore[union-attr]
            after_true(binding, head, replacement_event_id)
            return observed

        def held_in(
            connection, binding, head, replacement_event_id, reservation_event_id
        ) -> bool:
            # merge_flow._reservation_held_in, verbatim in shape.
            saved["guard_connections"].append(connection)  # type: ignore[union-attr]
            current = _active(
                connection, project_key=PROJECT, correction_id=correction_id
            )
            if current is None:
                return False
            if reservation_event_id is not None and current.event_id != (
                reservation_event_id
            ):
                return False
            return (
                current.candidate_sha == head
                and current.replacement_event_id == replacement_event_id
            )

        emitter = CandidateEmitter(
            projects={
                PROJECT: ProjectConfig(
                    linear_team="infrastructure",
                    repo_path=repo,
                    integration_branch="main",
                    github_repo="j-paterson/demo",
                )
            },
            git=git,
            manifest_root=manifest_root,
            delivery=_RaisingDeliverer(),
            now=lambda: NOW,
            lease_transfer=(
                lease_transfer
                if lease_transfer is not None
                else WorktreeLeases(database, EventStore(database))
            ),
            reviewer_ref=lambda project_key: _SOL_CUSTODY_WRITER_REF,
            correction_binding=prove,
            reserve_correction=reserve,
            reservation_held=held,
            reservation_held_in=held_in,
            withdrawn_cleanup=lambda binding, head, event_id: (
                service.converge_withdrawn_manifest(
                    project_key=PROJECT,
                    correction_id=correction_id,
                    candidate_sha=head,
                    replacement_event_id=event_id,
                    manifest_root=manifest_root,
                )
            ),
            provenance_store=provenance_store,
            implementer_seat=implementer_seat,
            attribution_context=attribution_context,
        )
        lane = ResolvedLane(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            lease_id=lease_id,
            path=repo,
            branch=BRANCH,
            expected_head=candidate_sha,
        )
        return emitter, lane, saved

    def _assert_custody_untouched(
        self, database: Database, lease_id: str, generation_before: int  # noqa: F811
    ) -> None:
        lease_row = database.execute(
            "SELECT writer_role, writer_generation, submitted_candidate_sha "
            "FROM worktree_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        assert lease_row["writer_role"] == "builder"
        assert int(lease_row["writer_generation"]) == generation_before
        assert lease_row["submitted_candidate_sha"] is None
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? "
                    "AND candidate_sha = ?",
                    (PROJECT, REPLACEMENT_SHA),
                )
            )
            == 0
        )
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM events WHERE event_type = "
                    "'worktree.writer_transferred'"
                )
            )
            == 0
        )

    def test_withdrawal_after_a_true_reservation_read_never_transfers_custody(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Merger finding on 2e1de25 (true -> continue race, the exact
        reproducer interleaving): ``reservation_held`` computes TRUE and
        the withdrawal commits before it returns; the emitter then
        reaches the fable -> sol hand-over. The proof for the exact
        originating reservation is re-evaluated INSIDE the transfer's
        own transaction as its guard, so custody never moves: no
        Sol-owned lease, no wake, the withdrawal's receipt converges the
        manifest, and the submission refuses typed."""

        import sqlite3

        from hermes_orchestrator.emission import EmissionBlocked
        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in as _active,
        )

        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        manifest_root = tmp_path / "manifests"
        manifest_root.mkdir(parents=True, exist_ok=True)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        withdrawn: dict[str, object] = {}

        def after_true(binding, head, replacement_event_id) -> None:
            withdrawn["outcome"] = service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=head,
                lease_id=lease_id,
                reason="withdraw after true reservation read",
                manifest_root=manifest_root,
            )

        generation_before = int(
            database.scalar(
                "SELECT writer_generation FROM worktree_leases WHERE lease_id = ?",
                (lease_id,),
            )
        )
        emitter, lane, saved = self._true_then_withdraw_emitter(
            database,
            repo,
            manifest_root,
            correction_id=correction_id,
            lease_id=lease_id,
            service=service,
            after_true=after_true,
        )
        with pytest.raises(EmissionBlocked, match="custody was not transferred"):
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    ISSUE_ID,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=lane,
                )
            )
        assert saved["reads"] == [True]
        assert len(saved["guard_connections"]) == 1
        assert isinstance(saved["guard_connections"][0], sqlite3.Connection)
        self._assert_custody_untouched(database, lease_id, generation_before)
        outcome = withdrawn["outcome"]
        assert outcome.kind == "reservation_released"
        assert outcome.manifest_removed is True
        assert list(manifest_root.iterdir()) == []
        assert _cleaned_states(database) == ["removed"]
        assert (
            _active(database, project_key=PROJECT, correction_id=correction_id)
            is None
        )
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "acknowledged"
        )

    def test_a_fixed_clock_aba_re_reservation_never_authorizes_stale_custody(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Merger reminder: the transfer guard re-proves the EXACT
        originating reservation event (epoch), not merely that some
        reservation names the same candidate and event. After the TRUE
        read, the withdrawal commits AND the same candidate re-reserves
        the same replacement event under epoch 1 (a fixed clock). The
        epoch-0 emitter's hand-over must still refuse: custody untouched,
        the epoch-1 reservation and its manifest intact."""

        from hermes_orchestrator.emission import EmissionBlocked
        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in as _active,
        )

        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        manifest_root = tmp_path / "manifests"
        manifest_root.mkdir(parents=True, exist_ok=True)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        aba: dict[str, object] = {}

        def after_true(binding, head, replacement_event_id) -> None:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=head,
                lease_id=lease_id,
                reason="withdraw after true reservation read",
                manifest_root=manifest_root,
            )
            with database.transaction() as connection:
                later = reserve_correction_binding_in(
                    connection,
                    EventStore(database),
                    binding=binding,
                    candidate_sha=head,
                    replacement_event_id=replacement_event_id,
                    now=NOW,
                )
            assert later.epoch == 1
            write_manifest(
                manifest_root,
                _manifest_for(
                    replacement_event_id, candidate_sha=head, binding=binding
                ),
                head_sha=head,
            )
            aba["later"] = later

        generation_before = int(
            database.scalar(
                "SELECT writer_generation FROM worktree_leases WHERE lease_id = ?",
                (lease_id,),
            )
        )
        emitter, lane, saved = self._true_then_withdraw_emitter(
            database,
            repo,
            manifest_root,
            correction_id=correction_id,
            lease_id=lease_id,
            service=service,
            after_true=after_true,
        )
        with pytest.raises(EmissionBlocked, match="custody was not transferred"):
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    ISSUE_ID,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=lane,
                )
            )
        assert saved["reads"] == [True]
        self._assert_custody_untouched(database, lease_id, generation_before)
        # The epoch-1 reservation is the live one -- same candidate, same
        # replacement event, DIFFERENT reservation event -- and its
        # manifest survives both the withdrawal's receipt and the
        # emitter's delegated cleanup.
        live = _active(database, project_key=PROJECT, correction_id=correction_id)
        assert live is not None
        assert live.epoch == 1
        assert live.event_id == aba["later"].event_id
        assert live.event_id != saved["reservation"].event_id
        assert (manifest_root / f"{live.replacement_event_id}.json").exists()
        assert _cleaned_states(database) == ["removed"]

    def _complete_provenance_store(self, database: Database) -> RolePackageStore:  # noqa: F811
        """The production-shaped store on the SAME database the boundary
        transaction runs on, with both package bindings the emitter
        resolves, so a capture would be ``captured`` (complete)."""

        store = RolePackageStore(database)
        store.bind("cell-1", 1, _package_snapshot("implementer-v1"))
        thread, _sep, generation = _SOL_CUSTODY_WRITER_REF.rpartition(":")
        store.bind(thread, int(generation), _package_snapshot("merger-v1"))
        return store

    @pytest.mark.parametrize("aba", [False, True], ids=["withdrawn", "aba-epoch-1"])
    def test_provenance_is_never_persisted_for_a_withdrawn_epoch(
        self, database: Database, repo, tmp_path, aba: bool  # noqa: F811
    ) -> None:
        """Consolidated correction P1 (provenance before the guard): with
        the production-shaped provenance store wired, the withdrawal
        commits after the True read. The boundary transaction rolls the
        capture back together with custody: no provenance row, no
        custody transfer, no wake, typed refusal -- and the same under a
        fixed-clock later-epoch ABA re-reservation."""

        from hermes_orchestrator.emission import EmissionBlocked
        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in as _active,
        )

        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        manifest_root = tmp_path / ("manifests-aba" if aba else "manifests")
        manifest_root.mkdir(parents=True, exist_ok=True)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        store = self._complete_provenance_store(database)

        def after_true(binding, head, replacement_event_id) -> None:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=head,
                lease_id=lease_id,
                reason="withdraw after true reservation read",
                manifest_root=manifest_root,
            )
            if aba:
                with database.transaction() as connection:
                    later = reserve_correction_binding_in(
                        connection,
                        EventStore(database),
                        binding=binding,
                        candidate_sha=head,
                        replacement_event_id=replacement_event_id,
                        now=NOW,
                    )
                assert later.epoch == 1
                write_manifest(
                    manifest_root,
                    _manifest_for(
                        replacement_event_id, candidate_sha=head, binding=binding
                    ),
                    head_sha=head,
                )

        generation_before = int(
            database.scalar(
                "SELECT writer_generation FROM worktree_leases "
                "WHERE lease_id = ?",
                (lease_id,),
            )
        )
        emitter, lane, saved = self._true_then_withdraw_emitter(
            database,
            repo,
            manifest_root,
            correction_id=correction_id,
            lease_id=lease_id,
            service=service,
            after_true=after_true,
            provenance_store=store,
            implementer_seat=lambda project_key, issue_id: ("cell-1", 1),
            attribution_context=_full_context,
        )
        with pytest.raises(EmissionBlocked, match="no provenance row was kept"):
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    ISSUE_ID,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=lane,
                )
            )
        assert saved["reads"] == [True]
        assert store.provenance(REPLACEMENT_SHA, PROJECT, ISSUE_ID) is None
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM candidate_provenance "
                    "WHERE candidate_sha = ?",
                    (REPLACEMENT_SHA,),
                )
            )
            == 0
        )
        self._assert_custody_untouched(database, lease_id, generation_before)
        live = _active(database, project_key=PROJECT, correction_id=correction_id)
        if aba:
            assert live is not None and live.epoch == 1
            assert (manifest_root / f"{live.replacement_event_id}.json").exists()
        else:
            assert live is None

    def test_partial_provenance_persists_the_boundary_fields_not_a_reresolved_identity(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Merger finding on 1de4d29: a partial capture rolled back with
        custody must be recorded standalone from the EXACT fields the
        boundary evaluated. With a resolver that answers no seat on the
        first resolution and a real package-bound seat on the next, the
        durable row must stay the original partial identity (no seat),
        the emission must block typed from that durable row, and a retry
        of the same candidate must still block -- never be unlocked by
        an identity the guarded boundary never observed."""

        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        manifest_root = tmp_path / "manifests"
        manifest_root.mkdir(parents=True, exist_ok=True)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        store = RolePackageStore(database)
        store.bind("cell-real", 2, _package_snapshot("implementer-v2"))
        thread, _sep, generation = _SOL_CUSTODY_WRITER_REF.rpartition(":")
        store.bind(thread, int(generation), _package_snapshot("merger-v1"))
        resolutions: list[object] = []

        def changing_seat(project_key: str, issue_id: str):
            # First resolution: no seat at all. Every later one: a real,
            # package-bound seat the boundary never saw.
            resolutions.append(None if not resolutions else ("cell-real", 2))
            return resolutions[-1]

        generation_before = int(
            database.scalar(
                "SELECT writer_generation FROM worktree_leases WHERE lease_id = ?",
                (lease_id,),
            )
        )
        emitter, lane, _saved = self._true_then_withdraw_emitter(
            database,
            repo,
            manifest_root,
            correction_id=correction_id,
            lease_id=lease_id,
            service=service,
            after_true=lambda binding, head, event_id: None,
            provenance_store=store,
            implementer_seat=changing_seat,
            attribution_context=_full_context,
        )
        result = asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE_ID,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=lane,
            )
        )
        assert result.intake == "blocked_provenance"
        assert result.delivery.reason == "provenance_partial"
        assert result.blocker is not None
        assert result.blocker.reason_code == "provenance_partial"
        # Resolved exactly once for this emission.
        assert resolutions == [None]
        row = store.provenance(REPLACEMENT_SHA, PROJECT, ISSUE_ID)
        assert row is not None
        assert row.capture_state == "partial"
        assert row.implementer_seat_id is None
        assert row.implementer_generation is None
        assert row.implementer_package_hash is None
        self._assert_custody_untouched(database, lease_id, generation_before)

        # A retry of the SAME candidate: the resolver would now answer the
        # real seat, but the write-once durable row is the original
        # partial identity, so the retry blocks from that row -- the
        # candidate is never unlocked by an identity the boundary never
        # observed, and custody still never moves.
        retry = asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE_ID,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=lane,
            )
        )
        assert retry.intake == "blocked_provenance"
        assert retry.blocker is not None
        assert retry.blocker.reason_code == "provenance_partial"
        assert resolutions == [None, ("cell-real", 2)]
        again = store.provenance(REPLACEMENT_SHA, PROJECT, ISSUE_ID)
        assert again is not None
        assert again.capture_state == "partial"
        assert again.implementer_seat_id is None
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM candidate_provenance "
                    "WHERE candidate_sha = ?",
                    (REPLACEMENT_SHA,),
                )
            )
            == 1
        )
        self._assert_custody_untouched(database, lease_id, generation_before)

    @pytest.mark.parametrize("aba", [False, True], ids=["withdrawn", "aba-epoch-1"])
    def test_already_sol_replay_re_proves_reservation_and_custody_under_the_lock(
        self, database: Database, repo, tmp_path, aba: bool  # noqa: F811
    ) -> None:
        """Consolidated correction P1 (already-Sol replay bypass): the
        lease already records Sol custody for this candidate, the
        unlocked read says "held", then a custody-return withdrawal
        lands. The replay must not proceed to the wake: the locked
        custody re-proof sees fable custody and the released
        reservation and refuses typed -- also under a later-epoch ABA
        re-reservation of the same candidate and event."""

        from hermes_orchestrator.emission import EmissionBlocked
        from hermes_orchestrator.lead_outbox import (
            active_correction_reservation_in as _active,
        )

        manifest_root = tmp_path / ("sol-aba" if aba else "sol")
        correction_id, lease_id = _reach_sol_owned_no_wake_state(
            database, repo, manifest_root
        )
        service = CandidateWithdrawal(
            database,
            EventStore(database),
            _good_sol_custody_probe(),
            now=lambda: NOW,
        )
        generation = int(
            database.scalar(
                "SELECT writer_generation FROM worktree_leases "
                "WHERE lease_id = ?",
                (lease_id,),
            )
        )

        def after_true(binding, head, replacement_event_id) -> None:
            outcome = service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=head,
                lease_id=lease_id,
                reason="custody return after the true read",
                manifest_root=manifest_root,
                expected_writer_ref=_SOL_CUSTODY_WRITER_REF,
                expected_writer_generation=generation,
            )
            assert outcome.kind == "reservation_released"
            if aba:
                with database.transaction() as connection:
                    later = reserve_correction_binding_in(
                        connection,
                        EventStore(database),
                        binding=binding,
                        candidate_sha=head,
                        replacement_event_id=replacement_event_id,
                        now=NOW,
                    )
                assert later.epoch == 1

        emitter, lane, saved = self._true_then_withdraw_emitter(
            database,
            repo,
            manifest_root,
            correction_id=correction_id,
            lease_id=lease_id,
            service=service,
            after_true=after_true,
        )
        with pytest.raises(EmissionBlocked, match="withdrawn during submission"):
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    ISSUE_ID,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=lane,
                )
            )
        assert saved["reads"] == [True]
        # The locked re-proof ran on the replay's own connection; the
        # deliverer (which raises when reached) was never reached.
        assert len(saved["guard_connections"]) == 1
        lease_row = database.execute(
            "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
            "WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        assert lease_row["writer_role"] == "builder"
        assert lease_row["submitted_candidate_sha"] is None
        assert (
            int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? "
                    "AND candidate_sha = ?",
                    (PROJECT, REPLACEMENT_SHA),
                )
            )
            == 0
        )
        live = _active(database, project_key=PROJECT, correction_id=correction_id)
        assert (live is not None and live.epoch == 1) if aba else live is None

    def test_registration_refuses_a_wake_naming_a_withdrawn_epoch_or_lost_custody(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Consolidated correction P1 (durable wake intent): a wake that
        names the reservation it was emitted under is registered only if
        that exact epoch is still active AND the lease is still
        sol-owned for the candidate, proven inside the registration
        transaction. A withdrawn epoch (with a later epoch active under
        the same candidate and event) and returned custody both refuse
        with no wake row and the correction untouched."""

        from hermes_orchestrator.lead_outbox import CorrectionRetirementRefused

        correction_id = _fixture(database, repo)
        seed_reviewer_channel(database)
        manifest_root = tmp_path / "manifests"
        binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            epoch0 = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-reg",
                now=NOW,
            )
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            lease_id=lease_id,
            reason="withdraw epoch 0",
            manifest_root=manifest_root,
        )
        with database.transaction() as connection:
            epoch1 = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-reg",
                now=NOW,
            )
        assert epoch1.epoch == 1 and epoch1.event_id != epoch0.event_id
        manifest_root.mkdir(parents=True, exist_ok=True)
        manifest = _manifest_for(
            "evt-reg", candidate_sha=REPLACEMENT_SHA, binding=binding
        )
        path = write_manifest(manifest_root, manifest, head_sha=REPLACEMENT_SHA)
        snapshot = read_manifest_snapshot(path, root=manifest_root)
        merger = build_merger(database, repo)

        def _wake_count() -> int:
            return int(
                database.scalar(
                    "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? "
                    "AND event_id = 'evt-reg'",
                    (PROJECT,),
                )
            )

        # (a) custody returned: the lease is fable-owned -> refused.
        stale_custody = wake_event_for(
            manifest, path, reservation_event_id=epoch1.event_id
        )
        with pytest.raises(ValueError, match="custody was returned"):
            merger.register_wake(PROJECT, stale_custody, manifest=snapshot)
        assert _wake_count() == 0

        # (b) custody held, but the wake names the WITHDRAWN epoch while
        # epoch 1 is active under the same candidate and event -> refused.
        WorktreeLeases(database, EventStore(database)).transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="thread-x:1",
            observed_head=REPLACEMENT_SHA,
            tree_clean=True,
            submitted_candidate_sha=REPLACEMENT_SHA,
        )
        stale_epoch = wake_event_for(
            manifest, path, reservation_event_id=epoch0.event_id
        )
        with pytest.raises(CorrectionRetirementRefused, match="reserved under epoch"):
            merger.register_wake(PROJECT, stale_epoch, manifest=snapshot)
        assert _wake_count() == 0
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "acknowledged"
        )

        # (c) the exact live epoch with Sol custody registers and retires.
        live = wake_event_for(manifest, path, reservation_event_id=epoch1.event_id)
        registration = merger.register_wake(PROJECT, live, manifest=snapshot)
        assert registration.state != "conflict"
        assert _wake_count() == 1
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == "resolved"
        )

    def test_replay_sweeps_a_manifest_written_after_an_absent_withdrawal(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Correction 07d8cd8b (late publication, crash variant): the
        withdrawal saw no manifest (receipt ``manifest_state ==
        "absent"``, converged ``already_absent``); an emitter that then
        crashed between its late write and its own reservation re-proof
        leaves the file behind. A replay revisits exactly that receipt,
        proves the full identity and liveness, removes the orphan and
        journals its own terminal receipt -- once."""

        correction_id = _fixture(database, repo)
        lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
        manifest_root = tmp_path / "manifests"
        manifest_root.mkdir(parents=True, exist_ok=True)
        binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=RACE_LOSER_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            reservation = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=RACE_LOSER_SHA,
                replacement_event_id="evt-late",
                now=NOW,
            )
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        first = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="withdraw before any manifest exists",
            manifest_root=manifest_root,
        )
        assert first.manifest_cleanup == "already_absent"
        assert _cleaned_states(database) == ["already_absent"]
        manifest_path = manifest_root / f"{reservation.replacement_event_id}.json"
        # The late write of a crashed emitter.
        write_manifest(
            manifest_root,
            _manifest_for(
                reservation.replacement_event_id,
                candidate_sha=RACE_LOSER_SHA,
                binding=binding,
            ),
            head_sha=RACE_LOSER_SHA,
        )
        assert manifest_path.exists()
        replay = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay after the late write",
            manifest_root=manifest_root,
        )
        assert replay.replayed is True
        assert replay.manifest_removed is True
        assert replay.manifest_cleanup == "removed"
        assert not manifest_path.exists()
        assert _cleaned_states(database) == ["already_absent", "removed"]
        assert _withdrawn_receipt_count(database) == 1
        # A further replay writes nothing more.
        before = _all_snapshots(database)
        again = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=RACE_LOSER_SHA,
            lease_id=lease_id,
            reason="replay again",
            manifest_root=manifest_root,
        )
        assert again.manifest_cleanup == "converged"
        assert _all_snapshots(database) == before


# ---------------------------------------------------------------------------
# 5. Sol-owned, no-wake custody return (INFRA-358 correction, "Separately,
#    [it] refuses every Sol-owned reservation with no registered wake").
# ---------------------------------------------------------------------------


_SOL_CUSTODY_WRITER_REF = "thr_sol_custody:1"


class _RaisingDeliverer:
    """Always raises -- delivery never completes, so no wake is ever
    registered even though the lease has already been handed to sol."""

    async def deliver(self, project_key: str, event: object) -> object:
        raise RuntimeError("simulated crash before delivery completed")


def _reach_sol_owned_no_wake_state(
    database: Database,  # noqa: F811
    repo,  # noqa: F811
    manifest_root,
) -> tuple[str, str]:
    """Reach 'lease transferred to sol, delivery failed, no wake ever
    registered' through the REAL ``CandidateEmitter.emit`` composition:
    real reservation/manifest code, the REAL ``WorktreeLeases`` as
    ``lease_transfer`` (so the real ``worktree_leases`` row becomes
    sol-owned), fake git/deliverer boundaries only. Mirrors
    ``tests.test_correction_reservation_replay.
    TestReplayConvergesAtEveryCrashBoundary.test_d``, extended with a
    ``reviewer_ref`` so the transferred lease records a real
    ``writer_ref`` the withdrawal's custody-return proof can be checked
    against.

    Returns ``(correction_id, lease_id)``.
    """

    correction_id = _fixture(database, repo)
    lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
    candidate_sha = REPLACEMENT_SHA

    git = FakeGitRunner(
        responses={
            ("status", "--porcelain"): "",
            ("rev-parse", "HEAD"): candidate_sha + "\n",
            ("rev-parse", "--abbrev-ref", "HEAD"): BRANCH + "\n",
            ("fetch", "--", "origin", "main"): "",
            ("fetch", "--", "origin", BRANCH): "",
            ("rev-parse", f"origin/{BRANCH}"): candidate_sha + "\n",
            ("merge-base", "HEAD", "origin/main"): BASE + "\n",
            ("diff", "--name-only", BASE, candidate_sha): "src/app.py\n",
            (
                "rev-parse",
                "--path-format=absolute",
                "--show-toplevel",
            ): str(repo) + "\n",
        }
    )

    def prove(project_key, issue_id, lane, head, correction_id):
        def is_ancestor(commit: str, descendant: str) -> bool:
            return descendant in ANCESTRY.get(commit, set())

        with database.transaction() as connection:
            return prove_correction_binding(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                branch=lane,
                candidate_sha=head,
                correction_id=correction_id,
                is_ancestor=is_ancestor,
            )

    def reserve(binding, head, replacement_event_id):
        with database.transaction() as connection:
            reservation = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=head,
                replacement_event_id=replacement_event_id,
                now=NOW,
            )
        return reservation.replacement_event_id

    manifest_root.mkdir(parents=True, exist_ok=True)
    emitter = CandidateEmitter(
        projects={
            PROJECT: ProjectConfig(
                linear_team="infrastructure",
                repo_path=repo,
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        git=git,
        manifest_root=manifest_root,
        delivery=_RaisingDeliverer(),
        now=lambda: NOW,
        lease_transfer=WorktreeLeases(database, EventStore(database)),
        reviewer_ref=lambda project_key: _SOL_CUSTODY_WRITER_REF,
        correction_binding=prove,
        reserve_correction=reserve,
    )
    resolved_lane = ResolvedLane(
        project_key=PROJECT,
        issue_id=ISSUE_ID,
        lease_id=lease_id,
        path=repo,
        branch=BRANCH,
        expected_head=candidate_sha,
    )
    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE_ID,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=resolved_lane,
            )
        )

    lease_row = database.execute(
        "SELECT writer_role, writer_ref, writer_generation, "
        "submitted_candidate_sha FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "reviewer"
    assert lease_row["writer_ref"] == _SOL_CUSTODY_WRITER_REF
    assert lease_row["submitted_candidate_sha"] == candidate_sha
    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM wake_deliveries WHERE project_key = ? "
                "AND candidate_sha = ?",
                (PROJECT, candidate_sha),
            )
        )
        == 0
    )
    return correction_id, lease_id


def _good_sol_custody_probe() -> _FakeCandidateProbe:
    return _FakeCandidateProbe(
        measurement=LaneHeadMeasurement(
            local_branch=BRANCH,
            local_head=REPLACEMENT_SHA,
            remote_head=REPLACEMENT_SHA,
            tree_clean=True,
        )
    )


class TestSolOwnedNoWakeCustodyReturn:
    def test_service_returns_custody_releases_the_reservation_and_removes_the_manifest(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        manifest_root = tmp_path / "manifests"
        correction_id, lease_id = _reach_sol_owned_no_wake_state(
            database, repo, manifest_root
        )

        service = CandidateWithdrawal(
            database,
            EventStore(database),
            _good_sol_custody_probe(),
            now=lambda: NOW,
        )
        outcome = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            lease_id=lease_id,
            reason="withdrawing before delivery ever completed",
            manifest_root=manifest_root,
            expected_writer_ref=_SOL_CUSTODY_WRITER_REF,
            expected_writer_generation=2,
        )
        assert outcome.kind == "reservation_released"
        assert outcome.manifest_removed is True
        assert outcome.manifest_cleanup == "removed"
        assert outcome.writer_generation_after == 3

        assert (
            active_correction_reservation_in(
                database, project_key=PROJECT, correction_id=correction_id
            )
            is None
        )
        lease_row = database.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        assert lease_row["writer_role"] == "builder"
        assert lease_row["writer_generation"] == 3
        assert lease_row["submitted_candidate_sha"] is None

        # One transfer event moved fable -> sol (the emitter's own
        # hand-over, reached via `_reach_sol_owned_no_wake_state`); this
        # withdrawal's OWN transfer -- the one back from sol -> fable --
        # is the one and only event carrying this reason.
        transfer_events = database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'worktree.writer_transferred' AND aggregate_id = ?",
            (lease_id,),
        ).fetchall()
        assert len(transfer_events) == 2
        withdrawal_transfers = [
            json.loads(row["payload_json"])
            for row in transfer_events
            if json.loads(row["payload_json"]).get("reason") == "reservation_withdrawn"
        ]
        assert len(withdrawal_transfers) == 1
        transfer_payload = withdrawal_transfers[0]
        assert transfer_payload["from_writer_role"] == "reviewer"
        assert transfer_payload["to_writer_role"] == "builder"

        withdrawn_events = database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'candidate_reservation.withdrawn'"
        ).fetchall()
        assert len(withdrawn_events) == 1
        withdrawn_payload = json.loads(withdrawn_events[0]["payload_json"])
        assert withdrawn_payload["lease_custody"] == "returned_from_sol"

        correction_row = database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()
        assert correction_row["state"] == "acknowledged"
        assert active_workers(database, project_key=PROJECT).count == 0

    def test_cli_returns_custody_with_writer_ref_and_generation(
        self, configured_repo: tuple, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        repo_root, state_dir = configured_repo
        manifest_root = state_dir / "manifests"
        database = Database.open(state_dir / "state.db")  # noqa: F811
        try:
            correction_id, lease_id = _reach_sol_owned_no_wake_state(
                database, repo_root, manifest_root
            )
        finally:
            database.close()

        _patch_candidate_probe(monkeypatch, _good_sol_custody_probe())

        result = invoke(
            [
                *base_arguments(configured_repo),
                "candidate-withdraw",
                "--project",
                PROJECT,
                "--issue",
                ISSUE_ID,
                "--sha",
                REPLACEMENT_SHA,
                "--lease",
                lease_id,
                "--correction",
                correction_id,
                "--before-registration",
                "--writer-ref",
                _SOL_CUSTODY_WRITER_REF,
                "--writer-generation",
                "2",
                "--reason",
                "withdrawing before delivery ever completed",
                "--json",
            ]
        )
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["kind"] == "reservation_released"
        assert payload["manifest_removed"] is True
        assert payload["writer_generation_after"] == 3

        database = Database.open(state_dir / "state.db")
        try:
            lease_row = database.execute(
                "SELECT writer_role, writer_generation FROM worktree_leases "
                "WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            assert lease_row["writer_role"] == "builder"
            assert lease_row["writer_generation"] == 3
        finally:
            database.close()

    def test_missing_writer_proof_refuses_custody_proof_required_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        manifest_root = tmp_path / "manifests"
        correction_id, lease_id = _reach_sol_owned_no_wake_state(
            database, repo, manifest_root
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database,
            EventStore(database),
            _good_sol_custody_probe(),
            now=lambda: NOW,
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "custody_proof_required"
        assert _all_snapshots(database) == before

    def test_dirty_tree_refuses_tree_dirty_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        manifest_root = tmp_path / "manifests"
        correction_id, lease_id = _reach_sol_owned_no_wake_state(
            database, repo, manifest_root
        )
        before = _all_snapshots(database)
        dirty_probe = _FakeCandidateProbe(
            measurement=LaneHeadMeasurement(
                local_branch=BRANCH,
                local_head=REPLACEMENT_SHA,
                remote_head=REPLACEMENT_SHA,
                tree_clean=False,
            )
        )
        service = CandidateWithdrawal(
            database, EventStore(database), dirty_probe, now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
                expected_writer_ref=_SOL_CUSTODY_WRITER_REF,
                expected_writer_generation=2,
            )
        assert refused.value.reason_code == "tree_dirty"
        assert _all_snapshots(database) == before


# ---------------------------------------------------------------------------
# 5. Fable-owned lease RETAINING a reviewed predecessor's sha (INFRA-365).
#
# A ``corrections_required`` return-to-builder
# (``ReviewService._return_writer_to_fable_in``) deliberately never clears
# ``submitted_candidate_sha`` on its return of the writer to ``fable`` --
# only a completed merge does (``clear_submitted_candidate=True``). A
# never-registered REPLACEMENT reservation opened afterwards therefore
# cannot satisfy the untouched fable shape's ``submitted_candidate_sha IS
# NULL`` predicate, even though nothing about the reservation is actually
# wrong -- this used to strand it behind ``lease_mismatch`` forever
# (submit refuses ``correction_binding_competing``, withdraw refused
# ``lease_mismatch``). This section proves the narrower, additionally
# proven withdrawal path that admits exactly this shape.
# ---------------------------------------------------------------------------

_PREDECESSOR_WRITER_REF = "thread-predecessor:1"


def _corrections_required_predecessor(
    database: Database,  # noqa: F811
    repo,  # noqa: F811
    *,
    predecessor_sha: str = PARENT_SHA,
    correction_reviewed_sha: str | None = None,
    review_state: str = "corrections_required",
    acknowledge: bool = True,
    final_writer_ref: str | None = None,
    write_review: bool = True,
    superseded_same_sha_history: bool = False,
) -> tuple[str, str]:
    """Seed the exact INFRA-365 live shape through the real durable
    transitions a genuine submit-review-return sequence leaves behind.

    A Builder submits ``predecessor_sha`` (fable -> sol, real
    ``WorktreeLeases.transfer_writer``), it is reviewed with
    ``review_state`` (a ``reviews`` row for
    ``(project_key, issue_id, predecessor_sha)``, unless
    ``write_review`` is False), a correction packet is returned for
    ``correction_reviewed_sha`` (defaults to ``predecessor_sha`` --
    override to build the mismatched-predecessor negative fixture) via
    the real ``LeadCorrectionOutbox.deliver_in`` (``return_correction``),
    and the writer returns sol -> fable exactly the way
    ``ReviewService._return_writer_to_fable_in`` does it:
    ``observed_head == predecessor_sha`` and
    ``clear_submitted_candidate`` never passed, so
    ``submitted_candidate_sha`` STAYS ``predecessor_sha`` on the lease
    (``worktrees.WorktreeLeases.transfer_writer_in`` -- "A correction
    return preserves it"). ``final_writer_ref`` overrides the return's
    own ``to_writer_ref`` (every real return-to-fable call site passes
    ``None``) to build the writer_ref-non-null negative fixture.

    ``superseded_same_sha_history`` (Merger correction fe082f4483f54):
    when True, an EARLIER ``reviews`` row for this SAME
    ``predecessor_sha``, already ``state = 'superseded'``, is inserted
    first -- exactly the durable shape ``reviews.py`` (~3550-3595)
    leaves behind when the exact same candidate SHA is legitimately
    resubmitted and re-reviewed (migration 0067's own documented case),
    producing a different ``review_id`` for the CURRENT row. Proves the
    withdrawal's predecessor-review predicate tolerates this real
    history rather than choking on the non-unique
    ``(project_key, issue_id, reviewed_sha)`` identity.

    Returns ``(correction_id, lease_id)``.
    """

    reviewed_sha = (
        correction_reviewed_sha
        if correction_reviewed_sha is not None
        else predecessor_sha
    )
    seed_cell(database)
    seed_issue(database, ISSUE_ID, state="in_development")
    start_builder_attempt(database, ISSUE_ID)
    lease_id = seed_worktree_lease(database, ISSUE_ID, repo)
    leases = WorktreeLeases(database, EventStore(database))
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=_PREDECESSOR_WRITER_REF,
        observed_head=predecessor_sha,
        tree_clean=True,
        submitted_candidate_sha=predecessor_sha,
    )
    if write_review:
        with database.transaction() as connection:
            if superseded_same_sha_history:
                earlier = (NOW - timedelta(hours=1)).isoformat()
                connection.execute(
                    "INSERT INTO reviews("
                    "review_id, project_key, issue_id, event_id, "
                    "repository, branch, pr_number, reviewed_sha, state, "
                    "created_at, updated_at) VALUES (?, ?, ?, ?, "
                    "'j-paterson/demo', ?, 9199, ?, 'superseded', ?, ?)",
                    (
                        f"review-{ISSUE_ID}-{predecessor_sha[:8]}-prior",
                        PROJECT,
                        ISSUE_ID,
                        f"event-{ISSUE_ID}-{predecessor_sha[:8]}-prior",
                        BRANCH,
                        predecessor_sha,
                        earlier,
                        earlier,
                    ),
                )
            connection.execute(
                "INSERT INTO reviews("
                "review_id, project_key, issue_id, event_id, repository, "
                "branch, pr_number, reviewed_sha, state, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, 'j-paterson/demo', ?, "
                "9200, ?, ?, ?, ?)",
                (
                    f"review-{ISSUE_ID}-{predecessor_sha[:8]}",
                    PROJECT,
                    ISSUE_ID,
                    f"event-{ISSUE_ID}-{predecessor_sha[:8]}",
                    BRANCH,
                    predecessor_sha,
                    review_state,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
    correction_id = return_correction(database, ISSUE_ID, reviewed_sha=reviewed_sha)
    if acknowledge:
        acknowledge_correction(database, correction_id)
    leases.transfer_writer(
        lease_id,
        expected_writer_role="sol",
        expected_writer_ref=_PREDECESSOR_WRITER_REF,
        to_writer_role="fable",
        to_writer_ref=final_writer_ref,
        observed_head=predecessor_sha,
        tree_clean=True,
    )
    return correction_id, lease_id


class TestFableOwnedRetainedPredecessorWithdrawal:
    def test_service_withdraws_the_replacement_preserving_predecessor_history(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reservation, manifest_path = _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        assert manifest_path.exists()

        lease_before = dict(
            database.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        )
        assert lease_before["writer_role"] == "builder"
        assert lease_before["writer_ref"] is None
        assert lease_before["submitted_candidate_sha"] == PARENT_SHA
        review_before = dict(
            database.execute(
                "SELECT * FROM reviews WHERE project_key = ? AND issue_id = ? "
                "AND reviewed_sha = ?",
                (PROJECT, ISSUE_ID, PARENT_SHA),
            ).fetchone()
        )
        assert review_before["state"] == "corrections_required"
        correction_before = dict(
            database.execute(
                "SELECT * FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
        )
        assert correction_before["state"] == "acknowledged"

        probe = _FakeCandidateProbe()
        service = CandidateWithdrawal(
            database, EventStore(database), probe, now=lambda: NOW
        )
        outcome = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            lease_id=lease_id,
            reason="superseded replacement; predecessor still corrections_required",
            manifest_root=manifest_root,
        )
        assert outcome.kind == "reservation_released"
        assert outcome.manifest_removed is True
        assert not manifest_path.exists()
        assert probe.calls == []  # no git measurement for a fable-owned shape

        assert (
            active_correction_reservation_in(
                database, project_key=PROJECT, correction_id=correction_id
            )
            is None
        )
        withdrawn_events = database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'candidate_reservation.withdrawn'"
        ).fetchall()
        assert len(withdrawn_events) == 1
        withdrawn_payload = json.loads(withdrawn_events[0]["payload_json"])
        assert withdrawn_payload["lease_custody"] == "fable"
        assert withdrawn_payload["candidate_sha"] == REPLACEMENT_SHA
        assert withdrawn_payload["correction_id"] == correction_id

        # The lease row is NEVER written on this path: the retained
        # predecessor sha (the review history) is preserved byte-for-byte.
        lease_after = dict(
            database.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        )
        assert lease_after == lease_before

        # The predecessor's review row is untouched -- this withdrawal
        # forges nothing.
        review_after = dict(
            database.execute(
                "SELECT * FROM reviews WHERE project_key = ? AND issue_id = ? "
                "AND reviewed_sha = ?",
                (PROJECT, ISSUE_ID, PARENT_SHA),
            ).fetchone()
        )
        assert review_after == review_before

        # The correction is still unresolved and unchanged: releasing an
        # UNRESOLVED reservation (``release_correction_reservation_in``)
        # never touches ``lead_corrections`` at all.
        correction_after = dict(
            database.execute(
                "SELECT * FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
        )
        assert correction_after == correction_before

    def test_replay_converges_with_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        first = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            lease_id=lease_id,
            reason="first withdrawal",
            manifest_root=manifest_root,
        )

        before_replay = _all_snapshots(database)
        replay = service.withdraw_unregistered_reservation(
            project_key=PROJECT,
            issue_id=ISSUE_ID,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            lease_id=lease_id,
            reason="replay",
            manifest_root=manifest_root,
        )
        assert replay.kind == "reservation_released"
        assert replay.replayed is True
        assert replay.event_id == first.event_id
        assert replay.candidate_sha == REPLACEMENT_SHA
        assert replay.lease_id == lease_id
        assert _all_snapshots(database) == before_replay

    def test_cli_withdraws_with_legitimate_superseded_same_sha_review_history(
        self, configured_repo: tuple
    ) -> None:
        """Merger correction fe082f4483f54: through the REAL
        ``candidate-withdraw --before-registration`` CLI entry point,
        with a legitimate SUPERSEDED review for the SAME predecessor
        sha sitting beside the one CURRENT ``corrections_required``
        review (exactly the resubmission shape migration 0067
        documents) -- the withdrawal must still succeed, and every
        review/correction/lease-history row (including the superseded
        one) is preserved byte-for-byte."""

        repo_root, state_dir = configured_repo
        manifest_root = state_dir / "manifests"
        database = Database.open(state_dir / "state.db")  # noqa: F811
        try:
            correction_id, lease_id = _corrections_required_predecessor(
                database, repo_root, superseded_same_sha_history=True
            )
            _reservation, manifest_path = _reserve_and_write_manifest(
                database,
                manifest_root,
                candidate_sha=REPLACEMENT_SHA,
                correction_id=correction_id,
                event_id="evt-cli-replacement",
            )
            reviews_before = _snapshot(database, "reviews")
            assert len(reviews_before) == 2  # superseded + current
            lease_before = dict(
                database.execute(
                    "SELECT * FROM worktree_leases WHERE lease_id = ?",
                    (lease_id,),
                ).fetchone()
            )
            correction_before = dict(
                database.execute(
                    "SELECT * FROM lead_corrections WHERE correction_id = ?",
                    (correction_id,),
                ).fetchone()
            )
        finally:
            database.close()
        assert manifest_path.exists()

        result = invoke(
            [
                *base_arguments(configured_repo),
                "candidate-withdraw",
                "--project",
                PROJECT,
                "--issue",
                ISSUE_ID,
                "--sha",
                REPLACEMENT_SHA,
                "--lease",
                lease_id,
                "--correction",
                correction_id,
                "--before-registration",
                "--reason",
                "superseded replacement; predecessor history preserved",
                "--json",
            ]
        )
        assert result.exit_code == 0
        payload = json.loads(result.stdout)
        assert payload["kind"] == "reservation_released"
        assert payload["manifest_removed"] is True
        assert not manifest_path.exists()

        database = Database.open(state_dir / "state.db")
        try:
            assert (
                active_correction_reservation_in(
                    database, project_key=PROJECT, correction_id=correction_id
                )
                is None
            )
            assert _snapshot(database, "reviews") == reviews_before
            lease_after = dict(
                database.execute(
                    "SELECT * FROM worktree_leases WHERE lease_id = ?",
                    (lease_id,),
                ).fetchone()
            )
            assert lease_after == lease_before
            correction_after = dict(
                database.execute(
                    "SELECT * FROM lead_corrections WHERE correction_id = ?",
                    (correction_id,),
                ).fetchone()
            )
            assert correction_after == correction_before
            withdrawn_events = database.execute(
                "SELECT 1 FROM events WHERE event_type = "
                "'candidate_reservation.withdrawn'"
            ).fetchall()
            assert len(withdrawn_events) == 1
        finally:
            database.close()

    def test_cli_replay_of_the_superseded_history_withdrawal_writes_nothing_new(
        self, configured_repo: tuple
    ) -> None:
        repo_root, state_dir = configured_repo
        manifest_root = state_dir / "manifests"
        database = Database.open(state_dir / "state.db")  # noqa: F811
        try:
            correction_id, lease_id = _corrections_required_predecessor(
                database, repo_root, superseded_same_sha_history=True
            )
            _reservation, _manifest_path = _reserve_and_write_manifest(
                database,
                manifest_root,
                candidate_sha=REPLACEMENT_SHA,
                correction_id=correction_id,
                event_id="evt-cli-replay",
            )
        finally:
            database.close()

        arguments = [
            *base_arguments(configured_repo),
            "candidate-withdraw",
            "--project",
            PROJECT,
            "--issue",
            ISSUE_ID,
            "--sha",
            REPLACEMENT_SHA,
            "--lease",
            lease_id,
            "--correction",
            correction_id,
            "--before-registration",
            "--reason",
            "superseded replacement; predecessor history preserved",
            "--json",
        ]
        first = invoke(arguments)
        assert first.exit_code == 0
        first_payload = json.loads(first.stdout)
        assert first_payload["kind"] == "reservation_released"

        database = Database.open(state_dir / "state.db")
        try:
            before_replay = _all_snapshots(database)
        finally:
            database.close()

        second = invoke(arguments)
        assert second.exit_code == 0
        second_payload = json.loads(second.stdout)
        assert second_payload["kind"] == "reservation_released"
        assert second_payload["replayed"] is True
        assert second_payload["event_id"] == first_payload["event_id"]
        assert second_payload["candidate_sha"] == REPLACEMENT_SHA
        assert second_payload["lease_id"] == lease_id
        # No duplicate release event, no duplicate withdrawn receipt:
        # the durable outcome is byte-identical, zero new writes.
        database = Database.open(state_dir / "state.db")
        try:
            after_replay = _all_snapshots(database)
        finally:
            database.close()
        assert after_replay == before_replay


class TestFableOwnedRetainedPredecessorRefusals:
    def test_mismatched_predecessor_sha_refuses_correction_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """The lease's retained sha must equal THIS correction's own
        ``reviewed_sha`` -- a lease that happens to retain some OTHER
        sha is no authority to release a reservation this correction
        holds."""

        correction_id, lease_id = _corrections_required_predecessor(
            database,
            repo,
            predecessor_sha=SECOND_PARENT_SHA,
            correction_reviewed_sha=PARENT_SHA,
        )
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "correction_mismatch"
        assert _all_snapshots(database) == before

    def test_predecessor_review_absent_refuses_predecessor_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, lease_id = _corrections_required_predecessor(
            database, repo, write_review=False
        )
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "predecessor_mismatch"
        assert _all_snapshots(database) == before

    def test_predecessor_review_approved_refuses_predecessor_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """A predecessor review that is APPROVED (or MERGED, or any
        other non-``corrections_required`` state) means custody was
        never legitimately handed back for rework -- this is not the
        supported shape."""

        correction_id, lease_id = _corrections_required_predecessor(
            database, repo, review_state="approved"
        )
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "predecessor_mismatch"
        assert _all_snapshots(database) == before

    def test_wrong_issue_lease_refuses_correction_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, _lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        seed_issue(database, "ENG-2", state="in_development")
        unrelated_lease_id = seed_worktree_lease(database, "ENG-2", repo)

        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id="ENG-2",
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=unrelated_lease_id,
                reason="wrong issue",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "correction_mismatch"
        assert _all_snapshots(database) == before

    def test_wrong_branch_lease_refuses_correction_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, _lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        leases = WorktreeLeases(database, EventStore(database))
        other_path = repo.parent / "wt-eng-1-other-branch"
        other_path.mkdir(parents=True, exist_ok=True)
        wrong_branch_lease = leases.register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                repo_path=str(repo),
                path=str(other_path),
                branch="feature/eng-1-other",
                remote="origin",
            )
        )

        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=wrong_branch_lease.lease_id,
                reason="wrong branch",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "correction_mismatch"
        assert _all_snapshots(database) == before

    def test_unknown_lease_id_refuses_lease_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, _lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id="lease-does-not-exist",
                reason="wrong lease",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "lease_mismatch"
        assert _all_snapshots(database) == before

    def test_writer_ref_non_null_refuses_lease_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Every real fable -> sol -> fable return writes
        ``writer_ref = NULL``; a non-``NULL`` value is never the
        supported shape."""

        correction_id, lease_id = _corrections_required_predecessor(
            database, repo, final_writer_ref="thread-unexpected:9"
        )
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "lease_mismatch"
        assert _all_snapshots(database) == before

    def test_wake_registered_for_reserved_candidate_refuses_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        _register_replacement(
            database,
            repo,
            correction_id=correction_id,
            candidate_sha=REPLACEMENT_SHA,
            event_id="evt-replacement",
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
            )
        assert refused.value.reason_code == "wake_registered"
        assert _all_snapshots(database) == before

    def test_committed_registration_then_withdrawal_refuses_wake_registered_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Deterministic order A, through the REAL registration path
        on a SECOND, separate real connection (not a raw pre-committed
        row): connection 1 completes ``codex_merger.CodexMerger.
        register_wake`` (via ``register_candidate_wake``) for the
        reserved candidate and closes; connection 2 (fresh) then
        attempts the withdrawal and refuses ``wake_registered``, zero
        writes -- read fresh inside its OWN transaction, never a stale
        pre-check."""

        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        path = database.path

        handle = Database.open(path)
        try:
            register_candidate_wake(
                handle,
                repo,
                issue_id=ISSUE_ID,
                candidate_sha=REPLACEMENT_SHA,
                event_id="evt-order-a",
                correction_id=correction_id,
                reserve=True,
                root=manifest_root,
            )
        finally:
            handle.close()

        handle2 = Database.open(path)
        try:
            before = _all_snapshots(handle2)
            service = CandidateWithdrawal(
                handle2, EventStore(handle2), _FakeCandidateProbe(), now=lambda: NOW
            )
            with pytest.raises(WithdrawalRefused) as refused:
                service.withdraw_unregistered_reservation(
                    project_key=PROJECT,
                    issue_id=ISSUE_ID,
                    correction_id=correction_id,
                    candidate_sha=REPLACEMENT_SHA,
                    lease_id=lease_id,
                    reason="oops",
                    manifest_root=manifest_root,
                )
            assert refused.value.reason_code == "wake_registered"
            assert _all_snapshots(handle2) == before
        finally:
            handle2.close()

    def test_committed_withdrawal_then_registration_refuses_without_reviving(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Deterministic order B, through the REAL registration path on
        a second real connection: connection 1 withdraws (releasing the
        reservation -- the epoch advances) and closes; connection 2
        (fresh) then attempts to COMPLETE registration under the SAME,
        now-stale reservation identity (``event_id`` "evt-order-b",
        epoch 0). ``codex_merger.CodexMerger.register_wake`` itself does
        not gate on reservation liveness, but the correction-retirement
        it runs INSIDE THE SAME TRANSACTION
        (``lead_outbox.retire_correction_in``) re-proves the ACTIVE
        reservation names this exact replacement candidate and event
        (its own comment: "a withdrawn candidate's stale identity is
        refused here, never silently accepted as a duplicate") -- so the
        refusal rolls back the WHOLE registration transaction, including
        the wake row it had just inserted. Nothing is revived: no wake
        row for the stale event, the correction's row is untouched, and
        the reservation stays released."""

        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-order-b",
                now=NOW,
            )
        path = database.path

        handle = Database.open(path)
        try:
            service = CandidateWithdrawal(
                handle, EventStore(handle), _FakeCandidateProbe(), now=lambda: NOW
            )
            outcome = service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="withdraw before the stale registration is completed",
            )
            assert outcome.kind == "reservation_released"
        finally:
            handle.close()

        correction_before = dict(
            database.execute(
                "SELECT * FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
        )

        handle2 = Database.open(path)
        try:
            with pytest.raises(CorrectionRetirementRefused):
                register_candidate_wake(
                    handle2,
                    repo,
                    issue_id=ISSUE_ID,
                    candidate_sha=REPLACEMENT_SHA,
                    event_id="evt-order-b",
                    binding=binding,
                    reserve=False,
                    root=tmp_path / "manifests-order-b",
                )
        finally:
            handle2.close()

        assert (
            database.execute(
                "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
                "AND event_id = ?",
                (PROJECT, "evt-order-b"),
            ).fetchone()
            is None
        )
        correction_after = dict(
            database.execute(
                "SELECT * FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            ).fetchone()
        )
        assert correction_after == correction_before
        assert (
            active_correction_reservation_in(
                database, project_key=PROJECT, correction_id=correction_id
            )
            is None
        )

    def test_two_real_connections_race_registration_against_withdrawal_exactly_one_wins(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """Genuine two-connection competing mutation (review-contract
        case: Competing mutation). The REAL production registration
        path (``register_candidate_wake`` -> ``CodexMerger.
        register_wake``) and the REAL withdrawal service race for the
        SAME already-reserved candidate, each opening its OWN
        ``Database.open`` handle on the same file from inside its own
        thread (SQLite connections are thread-owned) and released by a
        shared ``threading.Barrier`` right before its own transaction,
        exactly as ``tests.test_correction_reservation_replay.
        TestTwoRealConnectionsRaceTheSameCorrection`` and ``tests.
        test_execution_occupancy.
        TestOneAuthoritativeEffectiveLimit.
        test_two_connections_race_the_last_configured_narrow_slot``
        already do. Whichever side's ``BEGIN IMMEDIATE`` commits first
        wins; the loser re-reads fresh inside its own transaction and is
        refused -- both are real, gated, production outcomes (see the
        two deterministic-order tests above for each proved
        individually); this test proves the SQLite-level arbitration
        itself: EXACTLY one of the two ever succeeds, never both and
        never neither."""

        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        binding = prove_binding(
            database,
            issue_id=ISSUE_ID,
            branch=BRANCH,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-race",
                now=NOW,
            )

        manifest_root = tmp_path / "manifests-race"
        path = database.path
        barrier = threading.Barrier(2)
        outcomes: dict[str, tuple[str, object]] = {}

        def register() -> None:
            handle = Database.open(path)
            try:
                barrier.wait(timeout=30)
                try:
                    register_candidate_wake(
                        handle,
                        repo,
                        issue_id=ISSUE_ID,
                        candidate_sha=REPLACEMENT_SHA,
                        event_id="evt-race",
                        binding=binding,
                        reserve=False,
                        root=manifest_root,
                    )
                    outcomes["register"] = ("succeeded", None)
                except CorrectionRetirementRefused as error:
                    outcomes["register"] = ("refused", error)
            finally:
                handle.close()

        def withdraw() -> None:
            handle = Database.open(path)
            try:
                service = CandidateWithdrawal(
                    handle, EventStore(handle), _FakeCandidateProbe(), now=lambda: NOW
                )
                barrier.wait(timeout=30)
                try:
                    result = service.withdraw_unregistered_reservation(
                        project_key=PROJECT,
                        issue_id=ISSUE_ID,
                        correction_id=correction_id,
                        candidate_sha=REPLACEMENT_SHA,
                        lease_id=lease_id,
                        reason="racing withdrawal",
                    )
                    outcomes["withdraw"] = ("succeeded", result)
                except WithdrawalRefused as error:
                    outcomes["withdraw"] = ("refused", error)
            finally:
                handle.close()

        threads = [
            threading.Thread(target=register),
            threading.Thread(target=withdraw),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert set(outcomes) == {"register", "withdraw"}
        register_kind, _register_value = outcomes["register"]
        withdraw_kind, withdraw_value = outcomes["withdraw"]

        # Exactly one writer wins -- never both succeeding, never both
        # refused.
        assert {register_kind, withdraw_kind} == {"succeeded", "refused"}

        if register_kind == "succeeded":
            assert withdraw_kind == "refused"
            assert isinstance(withdraw_value, WithdrawalRefused)
            assert withdraw_value.reason_code == "wake_registered"
            assert (
                database.execute(
                    "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
                    "AND event_id = ?",
                    (PROJECT, "evt-race"),
                ).fetchone()
                is not None
            )
        else:
            assert register_kind == "refused"
            assert isinstance(_register_value, CorrectionRetirementRefused)
            assert withdraw_kind == "succeeded"
            assert (
                database.execute(
                    "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
                    "AND event_id = ?",
                    (PROJECT, "evt-race"),
                ).fetchone()
                is None
            )
            assert (
                active_correction_reservation_in(
                    database, project_key=PROJECT, correction_id=correction_id
                )
                is None
            )
        assert (manifest_root / "evt-race.json").exists()

    def test_review_present_for_reserved_candidate_refuses_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviews("
                "review_id, project_key, issue_id, event_id, repository, "
                "branch, pr_number, reviewed_sha, state, created_at, "
                "updated_at) VALUES (?, ?, ?, ?, 'j-paterson/demo', ?, "
                "9300, ?, 'approved', ?, ?)",
                (
                    f"review-{ISSUE_ID}-{REPLACEMENT_SHA[:8]}",
                    PROJECT,
                    ISSUE_ID,
                    f"event-{ISSUE_ID}-{REPLACEMENT_SHA[:8]}",
                    BRANCH,
                    REPLACEMENT_SHA,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "review_present"
        assert _all_snapshots(database) == before

    def test_verdict_present_for_reserved_candidate_refuses_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        stamp = NOW.isoformat()
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO submitted_verdicts("
                "event_id, project_key, issue_id, candidate_sha, "
                "reviewed_thread_id, reviewed_generation, verdict_json, "
                "state, created_at, updated_at) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"evt-verdict-{REPLACEMENT_SHA[:8]}",
                    PROJECT,
                    ISSUE_ID,
                    REPLACEMENT_SHA,
                    "thread-1",
                    1,
                    "{}",
                    "submitted",
                    stamp,
                    stamp,
                ),
            )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "verdict_present"
        assert _all_snapshots(database) == before

    def test_correction_retired_refuses_correction_mismatch_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        """No supported production path leaves an ACTIVE reservation
        naming this candidate while its own correction is independently
        ``resolved`` -- ``reserve_correction_binding_in`` refuses to
        reserve on a resolved correction at all, and the only way a
        correction resolves is the SAME reservation's own candidate
        registering its wake (which the ``wake_registered`` predicate
        above would catch first). This directly seeds that otherwise
        unreachable row state to prove the defensive predicate itself:
        a retired/resolved correction is never authority to release a
        reservation on the strength of a stale retained sha."""

        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_corrections SET state = 'resolved' "
                "WHERE correction_id = ?",
                (correction_id,),
            )

        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=REPLACEMENT_SHA,
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "correction_mismatch"
        assert _all_snapshots(database) == before

    def test_reservation_held_by_different_candidate_refuses_zero_writes(
        self, database: Database, repo, tmp_path  # noqa: F811
    ) -> None:
        correction_id, lease_id = _corrections_required_predecessor(database, repo)
        manifest_root = tmp_path / "manifests"
        _reserve_and_write_manifest(
            database,
            manifest_root,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
            event_id="evt-replacement",
        )
        before = _all_snapshots(database)
        service = CandidateWithdrawal(
            database, EventStore(database), _FakeCandidateProbe(), now=lambda: NOW
        )
        with pytest.raises(WithdrawalRefused) as refused:
            service.withdraw_unregistered_reservation(
                project_key=PROJECT,
                issue_id=ISSUE_ID,
                correction_id=correction_id,
                candidate_sha=RACE_LOSER_SHA,  # never reserved
                lease_id=lease_id,
                reason="oops",
                manifest_root=manifest_root,
            )
        assert refused.value.reason_code == "reservation_not_held"
        assert _all_snapshots(database) == before
