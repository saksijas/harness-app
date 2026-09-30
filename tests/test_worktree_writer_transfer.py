"""Verify the Fable -> Sol issue-worktree lease writer transfer (INFRA-222).

The immutable review artifact is the recorded candidate Git SHA; the
worktree directory is an operational resource whose EXCLUSIVE writer may
change. These tests prove the writer-transfer compare-and-swap on
``worktree_leases``: a fresh lease starts as Fable's; a fable -> sol
hand-over only succeeds when the tree is clean and the observed HEAD
equals the candidate SHA being submitted; a sol -> fable return (rework)
only succeeds when the worktree is unchanged from what was submitted;
every refusal leaves the row byte-identical; the generation-keyed
compare-and-swap defeats a concurrent/stale transfer attempt; and a
transaction that fails after the UPDATE rolls back cleanly so the
recorded owner survives a crash mid-transfer.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.worktrees import (
    RELOCATION_OWNER_PREFIX,
    CleanupBlocked,
    WorktreeLeaseInput,
    WorktreeLeases,
)

NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)
SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40
WORKTREE = "/repo/.worktrees/eng-431"
REPO = "/repo"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def leases(database: Database) -> WorktreeLeases:
    ids = iter(f"wt-{n}" for n in range(1, 20))
    return WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: next(ids),
    )


def register(leases: WorktreeLeases, issue_id: str = "ENG-431") -> str:
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path=REPO,
            path=WORKTREE,
            branch="feature/eng-431",
            remote="origin",
        )
    )
    return lease.lease_id


def row_snapshot(database: Database, lease_id: str) -> dict[str, object]:
    row = database.execute(
        "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
    ).fetchone()
    return dict(row)


def test_fresh_lease_is_writer_fable_generation_one(leases: WorktreeLeases) -> None:
    lease_id = register(leases)
    lease = leases.get(lease_id)
    assert lease.writer_role == "builder"
    assert lease.writer_ref is None
    assert lease.writer_generation == 1
    assert lease.submitted_candidate_sha is None
    assert lease.transferred_at is None


def test_fable_to_sol_transfer_records_candidate_and_bumps_generation(
    leases: WorktreeLeases,
) -> None:
    lease_id = register(leases)
    lease = leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-gen-1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    assert lease.writer_role == "reviewer"
    assert lease.writer_ref == "sol-gen-1"
    assert lease.writer_generation == 2
    assert lease.submitted_candidate_sha == SHA_A
    assert lease.transferred_at == NOW.isoformat()


def test_transfer_refuses_a_checkpoint_claimed_lease(
    leases: WorktreeLeases, database: Database
) -> None:
    """Sol INFRA-180 packet 1: a live checkpoint claim -- taken via the
    ``cleanup_owner``/``cleanup_claimed_at`` columns without moving
    ``state`` away from 'active'/'checkpointed' -- must fence a writer
    transfer exactly as a cleanup claim does, or a transfer could land
    between a checkpoint's callback validation and its git mutation.
    """

    lease_id = register(leases)
    leases.claim_checkpoint(
        lease_id,
        owner="checkpoint:tok-1",
        expected_writer_role="fable",
        expected_writer_generation=1,
    )
    before = row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="claimed by checkpoint"):
        leases.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-gen-1",
            observed_head=SHA_A,
            tree_clean=True,
            submitted_candidate_sha=SHA_A,
        )

    assert row_snapshot(database, lease_id) == before


def test_transfer_refuses_dirty_tree_and_leaves_row_unchanged(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = row_snapshot(database, lease_id)
    with pytest.raises(CleanupBlocked):
        leases.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-gen-1",
            observed_head=SHA_A,
            tree_clean=False,
            submitted_candidate_sha=SHA_A,
        )
    assert row_snapshot(database, lease_id) == before


def test_transfer_refuses_head_mismatch_with_candidate_sha(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = row_snapshot(database, lease_id)
    with pytest.raises(CleanupBlocked):
        leases.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-gen-1",
            observed_head=SHA_B,
            tree_clean=True,
            submitted_candidate_sha=SHA_A,
        )
    assert row_snapshot(database, lease_id) == before


def test_transfer_refuses_wrong_expected_writer(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = row_snapshot(database, lease_id)
    with pytest.raises(CleanupBlocked):
        leases.transfer_writer(
            lease_id,
            expected_writer_role="sol",
            expected_writer_ref=None,
            to_writer_role="fable",
            to_writer_ref=None,
            observed_head=SHA_A,
            tree_clean=True,
        )
    assert row_snapshot(database, lease_id) == before


def test_transfer_refuses_same_role_transfer(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = row_snapshot(database, lease_id)
    with pytest.raises(CleanupBlocked):
        leases.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="fable",
            to_writer_ref=None,
            observed_head=SHA_A,
            tree_clean=True,
        )
    assert row_snapshot(database, lease_id) == before


def test_sol_to_fable_return_requires_unchanged_head(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-gen-1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    before = row_snapshot(database, lease_id)
    # A rework return whose observed HEAD does not equal the recorded
    # submitted candidate SHA must be refused: rework makes no edits.
    with pytest.raises(CleanupBlocked):
        leases.transfer_writer(
            lease_id,
            expected_writer_role="sol",
            expected_writer_ref="sol-gen-1",
            to_writer_role="fable",
            to_writer_ref=None,
            observed_head=SHA_B,
            tree_clean=True,
        )
    assert row_snapshot(database, lease_id) == before

    lease = leases.transfer_writer(
        lease_id,
        expected_writer_role="sol",
        expected_writer_ref="sol-gen-1",
        to_writer_role="fable",
        to_writer_ref=None,
        observed_head=SHA_A,
        tree_clean=True,
    )
    assert lease.writer_role == "builder"
    assert lease.writer_ref is None
    assert lease.writer_generation == 3
    # The candidate SHA is unchanged by a rework return.
    assert lease.submitted_candidate_sha == SHA_A


def test_generation_keeps_increasing_across_repeated_round_trips(
    leases: WorktreeLeases,
) -> None:
    lease_id = register(leases)
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-gen-1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    leases.transfer_writer(
        lease_id,
        expected_writer_role="sol",
        expected_writer_ref="sol-gen-1",
        to_writer_role="fable",
        to_writer_ref=None,
        observed_head=SHA_A,
        tree_clean=True,
    )
    # A NEW candidate SHA after rework: a fresh fable -> sol transfer
    # must work and the generation must keep climbing monotonically.
    lease = leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-gen-2",
        observed_head=SHA_B,
        tree_clean=True,
        submitted_candidate_sha=SHA_B,
    )
    assert lease.writer_role == "reviewer"
    assert lease.writer_ref == "sol-gen-2"
    assert lease.writer_generation == 4
    assert lease.submitted_candidate_sha == SHA_B


def test_stale_concurrent_transfer_attempt_refused(
    leases: WorktreeLeases, database: Database
) -> None:
    """A second caller racing on the pre-transfer state loses (INFRA-222).

    Both callers observe the lease as fable-owned before either commits.
    The first transfer_writer call wins and bumps the generation; the
    second, still carrying its now-stale expected writer role, is
    refused by the same compare-and-swap that keys the UPDATE on
    (lease_id, writer_role, writer_generation) — exactly the mechanism
    that defeats a genuinely concurrent transfer.
    """

    lease_id = register(leases)
    winner = leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-winner",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    assert winner.writer_generation == 2
    before = row_snapshot(database, lease_id)
    with pytest.raises(CleanupBlocked):
        leases.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-loser",
            observed_head=SHA_A,
            tree_clean=True,
            submitted_candidate_sha=SHA_A,
        )
    after = row_snapshot(database, lease_id)
    assert after == before
    assert after["writer_generation"] == 2
    assert after["writer_ref"] == "sol-winner"


def test_transfer_rolls_back_cleanly_on_crash_after_update(
    leases: WorktreeLeases, database: Database
) -> None:
    """A failure after the UPDATE inside the same transaction rolls back.

    Crash recovery must never leave a half-transferred lease: the
    recorded owner before the crash is the owner that survives.
    """

    lease_id = register(leases)
    before = row_snapshot(database, lease_id)

    class Boom(RuntimeError):
        pass

    with pytest.raises(Boom), database.transaction() as connection:
        leases.transfer_writer_in(
            connection,
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-gen-1",
            observed_head=SHA_A,
            tree_clean=True,
            submitted_candidate_sha=SHA_A,
        )
        raise Boom("simulated crash after the UPDATE")

    after = row_snapshot(database, lease_id)
    assert after == before
    lease = leases.get(lease_id)
    assert lease.writer_role == "builder"
    assert lease.writer_generation == 1
    assert lease.submitted_candidate_sha is None


def test_writer_of_returns_live_triple(leases: WorktreeLeases) -> None:
    lease_id = register(leases)
    assert leases.writer_of("ENG-431") == ("builder", None, 1)
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-abc",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    assert leases.writer_of("ENG-431") == ("reviewer", "sol-abc", 2)


def test_writer_of_returns_none_for_unknown_issue(leases: WorktreeLeases) -> None:
    register(leases)
    assert leases.writer_of("ENG-999") is None


def _leases_with_clock(
    database: Database, clock: dict[str, datetime]
) -> WorktreeLeases:
    ids = iter(f"wt-{n}" for n in range(1, 20))
    return WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: clock["now"],
        ids=lambda: next(ids),
    )


def test_transfer_supersedes_an_expired_checkpoint_claim_without_another_checkpoint(
    database: Database,
) -> None:
    """Sol correction 8577cc63: a fresh checkpoint claim refuses the
    transfer; once that exact claim passes the documented TTL the transfer
    clears it atomically and succeeds, with no further checkpoint call."""

    from datetime import timedelta

    from hermes_orchestrator.worktrees import CHECKPOINT_CLAIM_TTL_SECONDS

    clock = {"now": NOW}
    leases = _leases_with_clock(database, clock)
    lease_id = register(leases)
    leases.claim_checkpoint(
        lease_id,
        owner="checkpoint:tok-1",
        expected_writer_role="fable",
        expected_writer_generation=1,
    )
    transfer = dict(
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-gen-1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    with pytest.raises(CleanupBlocked, match="claimed by checkpoint"):
        leases.transfer_writer(lease_id, **transfer)

    clock["now"] = NOW + timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS + 1)
    leases.transfer_writer(lease_id, **transfer)

    after = leases.get(lease_id)
    assert after.writer_role == "reviewer"
    assert after.writer_generation == 2
    assert after.cleanup_owner is None
    assert after.cleanup_claimed_at is None
    expired = database.execute(
        "SELECT count(*) AS n FROM events "
        "WHERE event_type = 'worktree.checkpoint_claim_expired' "
        "AND aggregate_id = ?",
        (lease_id,),
    ).fetchone()
    assert int(expired["n"]) == 1


def test_transfer_never_takes_over_a_cleanup_claim_or_a_live_checkpoint_claim(
    database: Database,
) -> None:
    """Sol correction 8577cc63: an ordinary cleanup claim (any age) and a
    checkpoint claim inside its TTL both keep the lease non-transferable."""

    from datetime import timedelta

    from hermes_orchestrator.worktrees import CHECKPOINT_CLAIM_TTL_SECONDS

    clock = {"now": NOW}
    leases = _leases_with_clock(database, clock)
    lease_id = register(leases)
    transfer = dict(
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-gen-1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    # A live checkpoint claim, one second short of the TTL.
    leases.claim_checkpoint(
        lease_id,
        owner="checkpoint:tok-1",
        expected_writer_role="fable",
        expected_writer_generation=1,
    )
    clock["now"] = NOW + timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS - 1)
    before = row_snapshot(database, lease_id)
    with pytest.raises(CleanupBlocked, match="claimed by checkpoint"):
        leases.transfer_writer(lease_id, **transfer)
    assert row_snapshot(database, lease_id) == before

    # An ordinary (non-checkpoint) owner on a live lease, however old,
    # is never superseded by a transfer.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_owner = 'cleanup-1', "
            "cleanup_claimed_at = ? WHERE lease_id = ?",
            ((NOW - timedelta(days=7)).isoformat(), lease_id),
        )
    clock["now"] = NOW + timedelta(days=30)
    before = row_snapshot(database, lease_id)
    with pytest.raises(CleanupBlocked, match="claimed by cleanup-1"):
        leases.transfer_writer(lease_id, **transfer)
    assert row_snapshot(database, lease_id) == before


def _claim_relocation(database: Database, lease_id: str, *, at: datetime) -> None:
    """Take the relocation's claim the way the service takes it: the
    existing cleanup columns, with a ``relocate:`` owner. No second
    mechanism, so nothing here is private to the relocation module."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_owner = ?, "
            "cleanup_claimed_at = ?, updated_at = ? WHERE lease_id = ?",
            (
                f"{RELOCATION_OWNER_PREFIX}reloc-1",
                at.isoformat(),
                at.isoformat(),
                lease_id,
            ),
        )


def test_transfer_refuses_a_lease_claimed_for_relocation(
    leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-385 correction packet 3: a relocation reserves the lease
    through the SAME ``cleanup_owner`` boundary, so the existing fence
    refuses a writer transfer inside the relocation window -- with no
    new code here -- and names the command that clears it."""

    lease_id = register(leases)
    _claim_relocation(database, lease_id, at=NOW)
    before = row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="claimed by relocate") as refused:
        leases.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-gen-1",
            observed_head=SHA_A,
            tree_clean=True,
            submitted_candidate_sha=SHA_A,
        )

    assert "worktree-relocate" in str(refused.value)
    assert row_snapshot(database, lease_id) == before


def test_transfer_supersedes_an_expired_relocation_claim_before_the_move(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-385 correction packet 3, the stated decision (first half):
    BEFORE the move the lease's own path is still a real directory, so
    an EXPIRED relocation claim reserves a lane that is exactly where
    the lease says it is. A writer transfer supersedes it atomically --
    the relocation simply starts over -- instead of the lane waiting on
    a caller that is gone."""

    from datetime import timedelta

    from hermes_orchestrator.worktrees import CHECKPOINT_CLAIM_TTL_SECONDS

    checkout = tmp_path / "repo-issue-ENG-431"
    checkout.mkdir()
    clock = {"now": NOW}
    leases = _leases_with_clock(database, clock)
    lease_id = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-431",
            repo_path=str(tmp_path / "repo"),
            path=str(checkout),
            branch="feature/eng-431",
            remote="origin",
        )
    ).lease_id
    _claim_relocation(database, lease_id, at=NOW)
    transfer = dict(
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-gen-1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )

    # A LIVE relocation claim always refuses, moved or not.
    with pytest.raises(CleanupBlocked, match="claimed by relocate"):
        leases.transfer_writer(lease_id, **transfer)

    clock["now"] = NOW + timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS + 1)
    leases.transfer_writer(lease_id, **transfer)

    after = leases.get(lease_id)
    assert after.writer_role == "reviewer"
    assert after.cleanup_owner is None and after.cleanup_claimed_at is None
    expired = database.execute(
        "SELECT count(*) AS n FROM events "
        "WHERE event_type = 'worktree.relocation_claim_expired' "
        "AND aggregate_id = ?",
        (lease_id,),
    ).fetchone()
    assert int(expired["n"]) == 1


def test_transfer_never_supersedes_a_relocation_claim_after_the_move(
    database: Database,
) -> None:
    """INFRA-385 correction packet 3, the stated decision (second half):
    once ``git worktree move`` has run, the lease's recorded path no
    longer exists. Handing the lane to another writer would hand it a
    checkout that is not there, so even an EXPIRED relocation claim
    stands -- and the refusal names the rerun that finishes the move."""

    from datetime import timedelta

    from hermes_orchestrator.worktrees import CHECKPOINT_CLAIM_TTL_SECONDS

    clock = {"now": NOW}
    leases = _leases_with_clock(database, clock)
    # ``WORKTREE`` is the moved-away path: it does not exist on disk.
    lease_id = register(leases)
    _claim_relocation(database, lease_id, at=NOW)
    clock["now"] = NOW + timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS + 1)
    before = row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="claimed by relocate") as refused:
        leases.transfer_writer(
            lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-gen-1",
            observed_head=SHA_A,
            tree_clean=True,
            submitted_candidate_sha=SHA_A,
        )

    assert "worktree-relocate" in str(refused.value)
    assert row_snapshot(database, lease_id) == before
