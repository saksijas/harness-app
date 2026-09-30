"""Verify withdrawal of a stale, never-delivered candidate submission
(INFRA-187).

The fixture shape mirrors the live defect this service recovers: a
``wake_deliveries`` row submitted by mistake at ``state = 'pending'``,
``attempts = 0``, unbound (no ``thread_id``/``generation``/``claim_token``);
a ``worktree_leases`` row with ``writer_role = 'sol'`` recording that
candidate as ``submitted_candidate_sha``; no ``reviews`` row and no
``submitted_verdicts`` row for it; and a branch that has since been reset
back to the reviewed PR #186 head (``BASE_SHA``), which is why the
mistaken candidate's SHA (``CANDIDATE_SHA``) can never be an acceptable
``expected_restored_head``.

A ``FakeLaneHeadProbe`` stands in for real git in most tests: tests select
exactly which of ``local_branch``/``local_head``/``remote_head``/
``tree_clean`` disagrees with the expected restored state, proving the
service refuses on git evidence before it ever opens a database
transaction. A separate section below exercises the REAL, subprocess-
backed ``GitLaneHeadProbe`` against a temporary git repository with a bare
remote, proving the actual argv shapes and the worktree-root proof.

The replay-proof tests intentionally include a set of FORGED-receipt
scenarios: an earlier version of this service inferred "already withdrawn"
from wake/lease column shape alone, and an independent review reproduced a
false success with mutually consistent forged receipts sitting alongside
an attempted/bound current wake row. Every one of those scenarios must
refuse here, never succeed.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.candidate_withdrawal import (
    CandidateWithdrawal,
    GitLaneHeadProbe,
    LaneHeadMeasurement,
    WithdrawalOutcome,
    WithdrawalRefused,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitResult

NOW = datetime(2026, 9, 7, 8, 0, tzinfo=UTC)

PROJECT_KEY = "agent-orchestration"
ISSUE_ID = "INFRA-187"
EVENT_ID = "fable_ready-infra-187-90e149e587fc-20260907T073324"
CANDIDATE_SHA = "90e149e587fc335b46c1222ffab68a2f8bd308f7"
BASE_SHA = "bace5e9ecc3c79ee976499ee131cbe5367e68034"
LEASE_ID = "e680846b287d4fcc8a95403cda3232c5"
WRITER_REF = "01a05ceb-3bda-7ee2-b1c0-b6215cc71d09:2"
WRITER_GENERATION = 6
LEASE_PATH = "/repo/.worktrees/infra-187"
LEASE_REPO_PATH = "/repo"
LEASE_BRANCH = "feature/infra-187"
LEASE_REMOTE = "origin"
REASON = "candidate submitted by mistake; withdrawing before delivery"

# The reviewed, already-merged PR #186 head the branch was reset back to.
# The mistaken candidate's own SHA must never be accepted as a restored
# head -- see test_refuses_when_expected_restored_head_is_the_mistake.
GOOD_MEASUREMENT = LaneHeadMeasurement(
    local_branch=LEASE_BRANCH,
    local_head=BASE_SHA,
    remote_head=BASE_SHA,
    tree_clean=True,
)


@dataclass
class FakeLaneHeadProbe:
    """A canned, testable stand-in for real git measurement."""

    measurement: LaneHeadMeasurement
    calls: list[tuple[str, str, str, str]] = field(default_factory=list)

    def measure(
        self, path: str, branch: str, remote: str, repo_path: str
    ) -> LaneHeadMeasurement:
        self.calls.append((path, branch, remote, repo_path))
        return self.measurement


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def probe() -> FakeLaneHeadProbe:
    return FakeLaneHeadProbe(measurement=GOOD_MEASUREMENT)


@pytest.fixture
def service(
    database: Database, events: EventStore, probe: FakeLaneHeadProbe
) -> CandidateWithdrawal:
    return CandidateWithdrawal(database, events, probe, now=lambda: NOW)


def seed(
    database: Database,
    *,
    project_key: str = PROJECT_KEY,
    issue_id: str = ISSUE_ID,
    event_id: str = EVENT_ID,
    candidate_sha: str = CANDIDATE_SHA,
    wake_state: str = "pending",
    attempts: int = 0,
    thread_id: str | None = None,
    generation: int | None = None,
    claim_token: str | None = None,
    claim_expires_at: str | None = None,
    lease_id: str = LEASE_ID,
    lease_state: str = "active",
    repo_path: str = LEASE_REPO_PATH,
    path: str = LEASE_PATH,
    branch: str = LEASE_BRANCH,
    remote: str = LEASE_REMOTE,
    writer_role: str = "sol",
    writer_ref: str | None = WRITER_REF,
    writer_generation: int = WRITER_GENERATION,
    submitted_candidate_sha: str | None = CANDIDATE_SHA,
    cleanup_owner: str | None = None,
) -> None:
    """Seed one wake + one lease row shaped like the live defect."""

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, "
            "generation, claim_token, claim_expires_at, attempts, "
            "created_at, updated_at"
            ") VALUES (?, ?, 'fable_ready', ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, "
            "0, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                project_key,
                event_id,
                issue_id,
                candidate_sha,
                BASE_SHA,
                branch,
                f"{path}/manifest.json",
                "digest-1",
                wake_state,
                thread_id,
                generation,
                claim_token,
                claim_expires_at,
                attempts,
                stamp,
                stamp,
            ),
        )
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at, writer_role, "
            "writer_ref, writer_generation, submitted_candidate_sha, "
            "cleanup_owner"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                lease_id,
                project_key,
                issue_id,
                repo_path,
                path,
                branch,
                remote,
                lease_state,
                stamp,
                stamp,
                writer_role,
                writer_ref,
                writer_generation,
                submitted_candidate_sha,
                cleanup_owner,
            ),
        )


def seed_terminal_state(
    database: Database,
    *,
    lease_generation: int = WRITER_GENERATION + 1,
    **overrides: object,
) -> None:
    """Seed a wake + lease pair that already has the STRICT terminal shape
    of a completed withdrawal: wake rejected/untouched, lease active,
    fable-owned, unref'd, with a null submitted SHA. Callers add (or omit)
    the durable receipts separately to probe exactly what the replay proof
    demands, and may override any field to build a scenario that only
    LOOKS terminal (e.g. an attempted current wake).
    """

    kwargs: dict[str, object] = {
        "wake_state": "rejected",
        "writer_role": "fable",
        "writer_ref": None,
        "writer_generation": lease_generation,
        "submitted_candidate_sha": None,
    }
    kwargs.update(overrides)
    seed(database, **kwargs)  # type: ignore[arg-type]


def add_extra_lease(
    database: Database,
    *,
    lease_id: str,
    project_key: str = PROJECT_KEY,
    issue_id: str = ISSUE_ID,
    state: str = "active",
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases("
            "lease_id, project_key, issue_id, repo_path, path, branch, "
            "remote, state, acquired_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                lease_id,
                project_key,
                issue_id,
                "/repo",
                f"/repo/.worktrees/{lease_id}",
                "feature/other",
                "origin",
                state,
                stamp,
                stamp,
            ),
        )


def add_extra_wake(
    database: Database,
    *,
    event_id: str,
    candidate_sha: str,
    state: str,
    project_key: str = PROJECT_KEY,
    issue_id: str = ISSUE_ID,
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, "
            "0, ?, 0, ?, ?)",
            (
                project_key,
                event_id,
                # The unique index is on (project_key, status, candidate_sha);
                # a distinct status keeps this a genuinely separate row from
                # the seeded one even though the candidate SHA matches.
                f"status-{event_id}",
                issue_id,
                candidate_sha,
                BASE_SHA,
                LEASE_BRANCH,
                f"{LEASE_PATH}/manifest.json",
                "digest-2",
                state,
                stamp,
                stamp,
            ),
        )


def add_review(database: Database, *, event_id: str, reviewed_sha: str) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"review-{event_id}",
                PROJECT_KEY,
                ISSUE_ID,
                event_id,
                "acme/repo",
                LEASE_BRANCH,
                1,
                reviewed_sha,
                "approved",
                stamp,
                stamp,
            ),
        )


def add_verdict(
    database: Database, *, event_id: str, candidate_sha: str
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts("
            "event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, state, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                event_id,
                PROJECT_KEY,
                ISSUE_ID,
                candidate_sha,
                "thread-1",
                1,
                "{}",
                "submitted",
                stamp,
                stamp,
            ),
        )


def insert_event(
    database: Database,
    events: EventStore,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    payload: dict[str, object],
    actor: str = "candidate_withdrawal",
    correlation_id: str | None = EVENT_ID,
) -> None:
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type=aggregate_type,
                aggregate_id=aggregate_id,
                actor=actor,
                correlation_id=correlation_id,
                payload=payload,
            ),
        )


def insert_raw_event(
    database: Database,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    payload_json: str,
    actor: str = "candidate_withdrawal",
    correlation_id: str | None = EVENT_ID,
) -> None:
    """Insert an event row with a caller-controlled raw ``payload_json``.

    Bypasses ``EventStore.append`` (which always serializes a valid JSON
    object) so a test can simulate a corrupted/malformed receipt row --
    malformed JSON or valid JSON that is not an object.
    """

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO events(event_id, occurred_at, event_type, "
            "aggregate_type, aggregate_id, correlation_id, actor, "
            "payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"raw-{event_type}-{aggregate_id}",
                stamp,
                event_type,
                aggregate_type,
                aggregate_id,
                correlation_id,
                actor,
                payload_json,
            ),
        )


def good_withdrawn_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "event_id": EVENT_ID,
        "candidate_sha": CANDIDATE_SHA,
        "issue_id": ISSUE_ID,
        "lease_id": LEASE_ID,
        "project_key": PROJECT_KEY,
        "prior_writer_ref": WRITER_REF,
        "expected_writer_generation": WRITER_GENERATION,
        "prior_writer_generation": WRITER_GENERATION,
        "writer_generation_after": WRITER_GENERATION + 1,
        "expected_restored_head": BASE_SHA,
        "measured_local_head": BASE_SHA,
        "measured_remote_head": BASE_SHA,
        "reason": REASON,
        "prior_state": "pending",
    }
    payload.update(overrides)
    return payload


def good_transfer_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "event_id": EVENT_ID,
        "candidate_sha": CANDIDATE_SHA,
        "issue_id": ISSUE_ID,
        "lease_id": LEASE_ID,
        "project_key": PROJECT_KEY,
        "prior_writer_ref": WRITER_REF,
        "expected_writer_generation": WRITER_GENERATION,
        "prior_writer_generation": WRITER_GENERATION,
        "writer_generation_after": WRITER_GENERATION + 1,
        "expected_restored_head": BASE_SHA,
        "measured_local_head": BASE_SHA,
        "measured_remote_head": BASE_SHA,
        "from_writer_role": "sol",
        "from_writer_ref": WRITER_REF,
        "to_writer_role": "fable",
        "to_writer_ref": None,
        "submitted_candidate_sha": None,
        "writer_generation": WRITER_GENERATION + 1,
        "reason": "candidate_withdrawn",
    }
    payload.update(overrides)
    return payload


def insert_good_receipts(database: Database, events: EventStore) -> None:
    insert_event(
        database,
        events,
        event_type="wake_delivery.withdrawn",
        aggregate_type="wake_delivery",
        aggregate_id=f"wake:{PROJECT_KEY}:{EVENT_ID}",
        payload=good_withdrawn_payload(),
    )
    insert_event(
        database,
        events,
        event_type="worktree.writer_transferred",
        aggregate_type="worktree_lease",
        aggregate_id=LEASE_ID,
        payload=good_transfer_payload(),
    )


def insert_withdrawn_receipt(
    database: Database, events: EventStore, **overrides: object
) -> None:
    correlation_id = overrides.pop("correlation_id", EVENT_ID)
    insert_event(
        database,
        events,
        event_type="wake_delivery.withdrawn",
        aggregate_type="wake_delivery",
        aggregate_id=f"wake:{PROJECT_KEY}:{EVENT_ID}",
        payload=good_withdrawn_payload(**overrides),  # type: ignore[arg-type]
        correlation_id=correlation_id,  # type: ignore[arg-type]
    )


def insert_transfer_receipt(
    database: Database, events: EventStore, **overrides: object
) -> None:
    correlation_id = overrides.pop("correlation_id", EVENT_ID)
    insert_event(
        database,
        events,
        event_type="worktree.writer_transferred",
        aggregate_type="worktree_lease",
        aggregate_id=LEASE_ID,
        payload=good_transfer_payload(**overrides),  # type: ignore[arg-type]
        correlation_id=correlation_id,  # type: ignore[arg-type]
    )


def wake_row(database: Database, event_id: str = EVENT_ID) -> dict[str, object]:
    row = database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT_KEY, event_id),
    ).fetchone()
    return dict(row)


def lease_row(database: Database, lease_id: str = LEASE_ID) -> dict[str, object]:
    row = database.execute(
        "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
    ).fetchone()
    return dict(row)


def event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def withdraw(service: CandidateWithdrawal, **overrides: object) -> WithdrawalOutcome:
    kwargs: dict[str, object] = {
        "project_key": PROJECT_KEY,
        "issue_id": ISSUE_ID,
        "event_id": EVENT_ID,
        "candidate_sha": CANDIDATE_SHA,
        "lease_id": LEASE_ID,
        "expected_writer_ref": WRITER_REF,
        "expected_writer_generation": WRITER_GENERATION,
        "expected_restored_head": BASE_SHA,
        "reason": REASON,
    }
    kwargs.update(overrides)
    return service.withdraw_stale_submission(**kwargs)  # type: ignore[arg-type]


def _assert_refused_no_writes(
    database: Database,
    service: CandidateWithdrawal,
    reason_code: str,
    **overrides: object,
) -> None:
    before_wake = wake_row(database)
    before_lease = lease_row(database)
    before_withdrawn = event_count(database, "wake_delivery.withdrawn")
    before_transferred = event_count(database, "worktree.writer_transferred")

    with pytest.raises(WithdrawalRefused) as excinfo:
        withdraw(service, **overrides)

    assert excinfo.value.reason_code == reason_code
    assert wake_row(database) == before_wake
    assert lease_row(database) == before_lease
    assert event_count(database, "wake_delivery.withdrawn") == before_withdrawn
    assert (
        event_count(database, "worktree.writer_transferred") == before_transferred
    )


# --------------------------------------------------------------------------
# Success
# --------------------------------------------------------------------------


def test_withdraws_the_live_defect_shape(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)

    outcome = withdraw(service)

    assert outcome.kind == "withdrawn"
    assert outcome.event_id == EVENT_ID
    assert outcome.candidate_sha == CANDIDATE_SHA
    assert outcome.lease_id == LEASE_ID
    assert outcome.writer_generation_after == WRITER_GENERATION + 1
    assert outcome.as_dict() == {
        "kind": "withdrawn",
        "event_id": EVENT_ID,
        "candidate_sha": CANDIDATE_SHA,
        "lease_id": LEASE_ID,
        "writer_generation_after": WRITER_GENERATION + 1,
    }
    assert probe.calls == [
        (LEASE_PATH, LEASE_BRANCH, LEASE_REMOTE, LEASE_REPO_PATH)
    ]

    wake = wake_row(database)
    assert wake["state"] == "rejected"

    lease = lease_row(database)
    assert lease["writer_role"] == "builder"
    assert lease["writer_ref"] is None
    assert lease["writer_generation"] == WRITER_GENERATION + 1
    assert lease["submitted_candidate_sha"] is None
    assert lease["transferred_at"] == NOW.isoformat()

    assert event_count(database, "wake_delivery.withdrawn") == 1
    assert event_count(database, "worktree.writer_transferred") == 1

    withdrawn_event = database.execute(
        "SELECT payload_json, correlation_id FROM events WHERE event_type = "
        "'wake_delivery.withdrawn'"
    ).fetchone()
    assert withdrawn_event["correlation_id"] == EVENT_ID
    withdrawn_payload = json.loads(withdrawn_event["payload_json"])
    assert withdrawn_payload["event_id"] == EVENT_ID
    assert withdrawn_payload["candidate_sha"] == CANDIDATE_SHA
    assert withdrawn_payload["lease_id"] == LEASE_ID
    assert withdrawn_payload["issue_id"] == ISSUE_ID
    assert withdrawn_payload["project_key"] == PROJECT_KEY
    assert withdrawn_payload["prior_writer_ref"] == WRITER_REF
    # The live incident's recorded generation is 6: persisted explicitly,
    # not merely inferable from prior/post.
    assert withdrawn_payload["expected_writer_generation"] == WRITER_GENERATION == 6
    assert withdrawn_payload["prior_writer_generation"] == WRITER_GENERATION
    assert withdrawn_payload["writer_generation_after"] == WRITER_GENERATION + 1
    assert withdrawn_payload["expected_restored_head"] == BASE_SHA
    assert withdrawn_payload["measured_local_head"] == BASE_SHA
    assert withdrawn_payload["measured_remote_head"] == BASE_SHA

    transfer_event = database.execute(
        "SELECT payload_json, correlation_id FROM events WHERE event_type = "
        "'worktree.writer_transferred'"
    ).fetchone()
    assert transfer_event["correlation_id"] == EVENT_ID
    transfer_payload = json.loads(transfer_event["payload_json"])
    assert transfer_payload["reason"] == "candidate_withdrawn"
    assert transfer_payload["event_id"] == EVENT_ID
    assert transfer_payload["expected_restored_head"] == BASE_SHA
    assert transfer_payload["expected_writer_generation"] == WRITER_GENERATION
    assert transfer_payload["writer_generation"] == WRITER_GENERATION + 1
    assert transfer_payload["writer_generation_after"] == WRITER_GENERATION + 1


def test_withdraws_successfully_despite_a_dangling_claim_expiry(
    database: Database, service: CandidateWithdrawal
) -> None:
    """A stale ``claim_expires_at`` left over from an already-superseded
    claim (``claim_token`` itself is already NULL) must not block a fresh
    withdrawal -- but the terminalization CAS must actively clear it so
    it never survives into the resulting row.
    """

    seed(database, claim_expires_at="2026-01-01T00:00:00+00:00")

    outcome = withdraw(service)

    assert outcome.kind == "withdrawn"
    wake = wake_row(database)
    assert wake["state"] == "rejected"
    assert wake["claim_token"] is None
    assert wake["claim_expires_at"] is None


# --------------------------------------------------------------------------
# Input validation: checked FIRST, before the git probe or any DB access
# --------------------------------------------------------------------------


def _assert_refused_before_any_probe_or_write(
    database: Database,
    service: CandidateWithdrawal,
    probe: FakeLaneHeadProbe,
    reason_code: str,
    **overrides: object,
) -> None:
    before_wake = wake_row(database)
    before_lease = lease_row(database)
    before_withdrawn = event_count(database, "wake_delivery.withdrawn")
    before_transferred = event_count(database, "worktree.writer_transferred")

    with pytest.raises(WithdrawalRefused) as excinfo:
        withdraw(service, **overrides)

    assert excinfo.value.reason_code == reason_code
    # The git probe was never even called: input validation runs before it.
    assert probe.calls == []
    assert wake_row(database) == before_wake
    assert lease_row(database) == before_lease
    assert event_count(database, "wake_delivery.withdrawn") == before_withdrawn
    assert (
        event_count(database, "worktree.writer_transferred") == before_transferred
    )


def test_refuses_float_expected_writer_generation_before_any_probe_call(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    """The fresh path used to accept ``6.0`` outright, producing a
    ``writer_generation_after`` of ``7.0`` -- only a REPLAY of the same
    call would eventually catch it via the receipt's own generation-type
    check. This must refuse immediately, before ever probing git.
    """

    seed(database)
    _assert_refused_before_any_probe_or_write(
        database,
        service,
        probe,
        "invalid_expected_writer_generation",
        expected_writer_generation=float(WRITER_GENERATION),
    )


def test_refuses_bool_expected_writer_generation_before_any_probe_call(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    """``bool`` is a subclass of ``int`` in Python (``True == 1``), so a
    naive ``isinstance``/``==`` check against a generation of ``1`` could
    silently accept it; ``type(value) is int`` refuses it outright,
    before the DB is ever read, regardless of what generation the lease
    actually holds.
    """

    seed(database)
    _assert_refused_before_any_probe_or_write(
        database,
        service,
        probe,
        "invalid_expected_writer_generation",
        expected_writer_generation=True,
    )


def test_refuses_empty_reason_before_any_probe_call(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    _assert_refused_before_any_probe_or_write(
        database, service, probe, "invalid_reason", reason=""
    )


def test_refuses_whitespace_only_reason_before_any_probe_call(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    _assert_refused_before_any_probe_or_write(
        database, service, probe, "invalid_reason", reason="   \t\n  "
    )


def test_refuses_non_string_reason_before_any_probe_call(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    _assert_refused_before_any_probe_or_write(
        database, service, probe, "invalid_reason", reason=12345
    )


# --------------------------------------------------------------------------
# Git-side head-proof refusals (before any transaction is opened)
# --------------------------------------------------------------------------


def test_refuses_dirty_tree(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    probe.measurement = replace(GOOD_MEASUREMENT, tree_clean=False)
    _assert_refused_no_writes(database, service, "tree_dirty")


def test_refuses_wrong_branch(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    probe.measurement = replace(GOOD_MEASUREMENT, local_branch="some-other-branch")
    _assert_refused_no_writes(database, service, "wrong_branch")


def test_refuses_local_head_mismatch(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    probe.measurement = replace(GOOD_MEASUREMENT, local_head="d" * 40)
    _assert_refused_no_writes(database, service, "head_mismatch")


def test_refuses_remote_head_mismatch(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    probe.measurement = replace(GOOD_MEASUREMENT, remote_head="d" * 40)
    _assert_refused_no_writes(database, service, "remote_mismatch")


def test_refuses_when_expected_restored_head_is_the_mistake(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    """The real incident: the operator must never pass the mistaken
    candidate SHA (90e149e...) as the expected restored head, even though
    it is the SHA on file as ``submitted_candidate_sha``. The lane's real,
    measured HEAD is bace5e9..., so asking for 90e149e... must refuse.
    """

    seed(database)
    _assert_refused_no_writes(
        database, service, "head_mismatch", expected_restored_head=CANDIDATE_SHA
    )


def test_refuses_head_drift_from_an_earlier_observation(
    database: Database, service: CandidateWithdrawal, probe: FakeLaneHeadProbe
) -> None:
    seed(database)
    # An operator (or the CLI packet) measured the lane earlier and
    # confirmed it; by the time this call runs, the lane has moved again.
    probe.measurement = replace(GOOD_MEASUREMENT, local_head="e" * 40)
    _assert_refused_no_writes(
        database, service, "head_drift", prior_measurement=GOOD_MEASUREMENT
    )


# --------------------------------------------------------------------------
# Wake predicate refusals
# --------------------------------------------------------------------------


def test_refuses_wake_with_a_prior_attempt(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, attempts=1)
    _assert_refused_no_writes(database, service, "wake_attempted")


def test_refuses_wake_bound_to_a_thread_and_generation(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, thread_id="thread-1", generation=1)
    _assert_refused_no_writes(database, service, "wake_bound")


def test_refuses_wake_with_a_claim_token(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, claim_token="tok-1")
    _assert_refused_no_writes(database, service, "wake_bound")


def test_refuses_wake_already_delivered(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, wake_state="delivered")
    _assert_refused_no_writes(database, service, "wake_not_pending")


def test_refuses_wrong_candidate_sha(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database)
    _assert_refused_no_writes(
        database, service, "wake_mismatch", candidate_sha="f" * 40
    )


def test_refuses_wrong_event_id(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database)
    _assert_refused_no_writes(
        database, service, "wake_mismatch", event_id="no-such-event"
    )


# --------------------------------------------------------------------------
# Review / verdict presence refusals
# --------------------------------------------------------------------------


def test_refuses_when_a_review_row_exists(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database)
    add_review(database, event_id=EVENT_ID, reviewed_sha=CANDIDATE_SHA)
    _assert_refused_no_writes(database, service, "review_present")


def test_refuses_when_a_submitted_verdict_exists(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database)
    add_verdict(database, event_id=EVENT_ID, candidate_sha=CANDIDATE_SHA)
    _assert_refused_no_writes(database, service, "verdict_present")


# --------------------------------------------------------------------------
# Lease predicate refusals
# --------------------------------------------------------------------------


def test_refuses_lease_already_writer_fable(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, writer_role="fable", writer_ref=None)
    _assert_refused_no_writes(database, service, "lease_mismatch")


def test_refuses_lease_with_a_different_writer_ref(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, writer_ref="some-other-ref:9")
    _assert_refused_no_writes(database, service, "lease_mismatch")


def test_refuses_lease_with_a_different_writer_generation(
    database: Database, service: CandidateWithdrawal
) -> None:
    """Authorization is bound to the caller's explicit
    ``expected_writer_generation``, not merely to whatever the row
    currently holds: a stale or wrong caller expectation must refuse.
    """

    seed(database)
    _assert_refused_no_writes(
        database,
        service,
        "lease_mismatch",
        expected_writer_generation=WRITER_GENERATION + 5,
    )


def test_refuses_lease_with_a_different_submitted_sha(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, submitted_candidate_sha="a" * 40)
    _assert_refused_no_writes(database, service, "lease_mismatch")


def test_refuses_lease_with_a_cleanup_owner_set(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database, cleanup_owner="cleanup:worker-1")
    _assert_refused_no_writes(database, service, "lease_claimed")


def test_refuses_a_checkpointed_lease(
    database: Database, service: CandidateWithdrawal
) -> None:
    """Only 'active' is accepted for this recovery; 'checkpointed' is a
    live lease state elsewhere in the system but is refused here rather
    than silently treated the same as 'active'.
    """

    seed(database, lease_state="checkpointed")
    _assert_refused_no_writes(database, service, "lease_not_active")


def test_refuses_a_second_live_lease_for_the_same_issue(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database)
    add_extra_lease(database, lease_id="other-lease-1")
    _assert_refused_no_writes(database, service, "conflicting_lease")


def test_refuses_a_conflicting_delivered_wake_for_the_same_sha(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database)
    add_extra_wake(
        database,
        event_id="other-event-1",
        candidate_sha=CANDIDATE_SHA,
        state="delivered",
    )
    _assert_refused_no_writes(database, service, "conflicting_claimant")


# --------------------------------------------------------------------------
# CAS drift: both compare-and-swap points, each proving full rollback
# --------------------------------------------------------------------------


def test_cas_drift_at_wake_terminalization_rolls_back_and_leaves_lease_untouched(
    database: Database,
    service: CandidateWithdrawal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed(database)
    before_lease = lease_row(database)

    original_terminalize = service._terminalize_wake

    def racing_terminalize(connection, **kwargs):  # type: ignore[no-untyped-def]
        # Simulate a concurrent claim landing between the predicate reads
        # above and this CAS: the row is no longer 'pending', so the real
        # CAS below will affect zero rows.
        connection.execute(
            "UPDATE wake_deliveries SET state = 'claimed' "
            "WHERE project_key = ? AND event_id = ?",
            (kwargs["project_key"], kwargs["event_id"]),
        )
        return original_terminalize(connection, **kwargs)

    monkeypatch.setattr(service, "_terminalize_wake", racing_terminalize)

    with pytest.raises(WithdrawalRefused) as excinfo:
        withdraw(service)

    assert excinfo.value.reason_code == "cas_drift"
    # The whole transaction rolled back, including the racing write.
    wake = wake_row(database)
    assert wake["state"] == "pending"
    assert lease_row(database) == before_lease
    assert event_count(database, "wake_delivery.withdrawn") == 0
    assert event_count(database, "worktree.writer_transferred") == 0


def test_cas_drift_at_lease_transfer_rolls_back_wake_and_both_events_too(
    database: Database,
    service: CandidateWithdrawal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The injection lands AFTER the wake was already terminalized and its
    ``wake_delivery.withdrawn`` event already appended in this same
    transaction, but BEFORE the lease UPDATE. A failure discovered this
    late must still roll back everything -- the wake CAS, the appended
    event, and (trivially) the lease -- not just the second CAS.
    """

    seed(database)
    before_wake = wake_row(database)
    before_lease = lease_row(database)

    original_transfer = service._transfer_lease_to_fable

    def racing_transfer(connection, **kwargs):  # type: ignore[no-untyped-def]
        # A concurrent transfer bumps the generation directly, so the
        # real CAS below (bound to the caller's expected_writer_generation)
        # affects zero rows.
        connection.execute(
            "UPDATE worktree_leases SET writer_generation = "
            "writer_generation + 1 WHERE lease_id = ?",
            (kwargs["lease_id"],),
        )
        return original_transfer(connection, **kwargs)

    monkeypatch.setattr(service, "_transfer_lease_to_fable", racing_transfer)

    with pytest.raises(WithdrawalRefused) as excinfo:
        withdraw(service)

    assert excinfo.value.reason_code == "cas_drift"
    assert wake_row(database) == before_wake
    assert lease_row(database) == before_lease
    assert event_count(database, "wake_delivery.withdrawn") == 0
    assert event_count(database, "worktree.writer_transferred") == 0


# --------------------------------------------------------------------------
# Partial prior state
# --------------------------------------------------------------------------


def test_refuses_partial_prior_state(
    database: Database, service: CandidateWithdrawal
) -> None:
    # The wake half completed but the lease half did not -- as if a crash
    # or a bug landed only one CAS. Never silently finish the other half.
    seed(database, wake_state="rejected")
    _assert_refused_no_writes(database, service, "partial_prior_state")


def test_refuses_partial_prior_state_when_current_wake_was_attempted(
    database: Database, service: CandidateWithdrawal
) -> None:
    """The wake's `state` column reads 'rejected' but it was actually
    attempted -- not the strict, untouched-then-rejected shape a genuine
    withdrawal leaves. This is the exact current-row shape an earlier,
    incomplete replay check failed to examine.
    """

    seed_terminal_state(database, attempts=1)
    _assert_refused_no_writes(database, service, "partial_prior_state")


def test_refuses_partial_prior_state_when_current_wake_is_bound(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database, thread_id="thread-1", generation=1)
    _assert_refused_no_writes(database, service, "partial_prior_state")


def test_refuses_partial_prior_state_when_current_wake_has_a_claim_token(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database, claim_token="tok-1")
    _assert_refused_no_writes(database, service, "partial_prior_state")


def test_refuses_partial_prior_state_when_fable_writer_ref_is_not_null(
    database: Database, service: CandidateWithdrawal
) -> None:
    """The lease reads writer_role = 'fable' but its writer_ref was never
    actually cleared -- not the strict shape a genuine return leaves.
    """

    seed_terminal_state(database, writer_ref="a-stray-ref")
    _assert_refused_no_writes(database, service, "partial_prior_state")


def test_refuses_partial_prior_state_when_current_wake_has_a_dangling_claim_expiry(
    database: Database, service: CandidateWithdrawal
) -> None:
    """The wake's ``state`` column reads 'rejected' with attempts=0 and no
    thread/generation/claim_token -- but a dangling ``claim_expires_at``
    survives. That is not the fully clean terminal shape a genuine
    withdrawal leaves (see ``_terminalize_wake``, which always clears it).
    """

    seed_terminal_state(database, claim_expires_at="2026-01-01T00:00:00+00:00")
    _assert_refused_no_writes(database, service, "partial_prior_state")


def test_refuses_partial_prior_state_when_fable_lease_has_a_cleanup_owner(
    database: Database, service: CandidateWithdrawal
) -> None:
    """The lease is fable-owned with a null submitted SHA -- but a
    cleanup claim has since landed on it. Replay requires
    ``cleanup_owner IS NULL`` on the fable-owned lease too.
    """

    seed_terminal_state(database, cleanup_owner="cleanup:worker-1")
    _assert_refused_no_writes(database, service, "partial_prior_state")


# --------------------------------------------------------------------------
# Idempotent replay: genuine success
# --------------------------------------------------------------------------


def test_replay_after_success_is_idempotent(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed(database)
    first = withdraw(service)
    assert first.kind == "withdrawn"

    second = withdraw(service)

    assert second.kind == "already_reconciled"
    assert second.event_id == EVENT_ID
    assert second.candidate_sha == CANDIDATE_SHA
    assert second.lease_id == LEASE_ID
    assert second.writer_generation_after == WRITER_GENERATION + 1
    # No further writes: still exactly one of each event.
    assert event_count(database, "wake_delivery.withdrawn") == 1
    assert event_count(database, "worktree.writer_transferred") == 1


def test_replay_succeeds_despite_an_older_withdrawal_receipt_on_the_same_lease(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    """An OLDER, unrelated withdrawal (a different candidate, submitted
    and withdrawn earlier) also left a ``worktree.writer_transferred``
    receipt with ``aggregate_id = LEASE_ID`` -- the SAME lease, since a
    lease is reused across an issue's lifetime. Without scoping the
    receipt query by ``correlation_id = event_id``, this older receipt
    would make the query for the CURRENT withdrawal's receipt ambiguous
    (two rows) and wrongly refuse a genuine replay.
    """

    older_event_id = "fable_ready-infra-187-aaaaaaaaaaaa-20260101T000000"
    older_candidate_sha = "c" * 40
    insert_event(
        database,
        events,
        event_type="wake_delivery.withdrawn",
        aggregate_type="wake_delivery",
        aggregate_id=f"wake:{PROJECT_KEY}:{older_event_id}",
        payload=good_withdrawn_payload(
            event_id=older_event_id,
            candidate_sha=older_candidate_sha,
            expected_writer_generation=WRITER_GENERATION - 2,
            prior_writer_generation=WRITER_GENERATION - 2,
            writer_generation_after=WRITER_GENERATION - 1,
        ),
        correlation_id=older_event_id,
    )
    insert_event(
        database,
        events,
        event_type="worktree.writer_transferred",
        aggregate_type="worktree_lease",
        aggregate_id=LEASE_ID,  # the SAME lease as the current withdrawal
        payload=good_transfer_payload(
            event_id=older_event_id,
            candidate_sha=older_candidate_sha,
            expected_writer_generation=WRITER_GENERATION - 2,
            prior_writer_generation=WRITER_GENERATION - 2,
            writer_generation_after=WRITER_GENERATION - 1,
            writer_generation=WRITER_GENERATION - 1,
        ),
        correlation_id=older_event_id,
    )

    seed_terminal_state(database)
    insert_good_receipts(database, events)  # the CURRENT withdrawal's pair

    outcome = withdraw(service)

    assert outcome.kind == "already_reconciled"
    assert outcome.writer_generation_after == WRITER_GENERATION + 1


def test_replay_refuses_review_present_even_with_a_valid_receipt_pair(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    """A prior version of this check ran the review/verdict predicates
    only on the FRESH path, so a terminal-shaped wake/lease plus a fully
    valid receipt pair could return ``already_reconciled`` even with a
    current review recorded for this exact candidate. That predicate must
    hold on every path -- replay included -- so this must still refuse.
    """

    seed_terminal_state(database)
    insert_good_receipts(database, events)
    add_review(database, event_id=EVENT_ID, reviewed_sha=CANDIDATE_SHA)
    _assert_refused_no_writes(database, service, "review_present")


def test_replay_refuses_verdict_present_even_with_a_valid_receipt_pair(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_good_receipts(database, events)
    add_verdict(database, event_id=EVENT_ID, candidate_sha=CANDIDATE_SHA)
    _assert_refused_no_writes(database, service, "verdict_present")


# --------------------------------------------------------------------------
# Idempotent replay: receipt-proof regressions (every one refuses, never
# a false "already_reconciled") -- including the forged-receipt scenarios
# an earlier version of this check failed to catch.
# --------------------------------------------------------------------------


def test_replay_refuses_wrong_candidate_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, candidate_sha="f" * 40)
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_wrong_candidate")


def test_replay_refuses_wrong_issue_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, issue_id="INFRA-999")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_wrong_issue")


def test_replay_refuses_unrelated_lease_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, lease_id="some-unrelated-lease")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_unrelated_lease")


def test_replay_refuses_wrong_project_key_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, project_key="some-other-project")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_wrong_correlation_id_on_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    """The event's own ``correlation_id`` column -- not just its payload
    body -- must agree with the identity being replayed. The receipt
    query itself is scoped by ``correlation_id = event_id`` (the same
    scoping that makes an older withdrawal's receipts on the same lease
    harmless), so a receipt at the wrong correlation is not merely
    rejected on inspection -- it is never found at all.
    """

    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, correlation_id="a-different-event")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_missing")


def test_replay_refuses_wrong_prior_writer_ref_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, prior_writer_ref="some-other-ref:9")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_wrong_prior_writer_generation_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(
        database, events, prior_writer_generation=WRITER_GENERATION - 1
    )
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_generation_changed")


def test_replay_refuses_corrupted_expected_writer_generation_field(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    """``expected_writer_generation`` is persisted as its OWN explicit
    field (in addition to prior/post) and checked for exact equality
    against the caller's live value (6 for this incident) at replay --
    corrupting it alone, with prior/post left otherwise consistent with
    each other, must still refuse.
    """

    seed_terminal_state(database)
    insert_withdrawn_receipt(
        database, events, expected_writer_generation=WRITER_GENERATION - 1
    )
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(
        database,
        service,
        "replay_generation_changed",
        expected_writer_generation=WRITER_GENERATION,
    )


def test_replay_refuses_corrupted_expected_writer_generation_in_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    """Same proof as above, but corrupting the TRANSFER receipt's
    ``expected_writer_generation`` instead of the withdrawn one -- both
    receipts are checked independently, not just one representative.
    """

    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(
        database, events, expected_writer_generation=WRITER_GENERATION - 1
    )
    _assert_refused_no_writes(
        database,
        service,
        "replay_generation_changed",
        expected_writer_generation=WRITER_GENERATION,
    )


def test_replay_refuses_wrong_expected_restored_head_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, expected_restored_head="f" * 40)
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_wrong_measured_local_head_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, measured_local_head="f" * 40)
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_wrong_measured_remote_head_in_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, measured_remote_head="f" * 40)
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_wrong_transfer_from_to_fields(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(database, events, to_writer_role="sol")
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_non_null_to_writer_ref_in_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(database, events, to_writer_ref="unexpected-ref")
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_when_writer_generation_has_moved_on(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    # The lease's CURRENT generation (8) no longer matches what the
    # receipts recorded as the post-transfer generation (7): something
    # transferred this lease again since the withdrawal completed.
    seed_terminal_state(database, lease_generation=WRITER_GENERATION + 2)
    insert_good_receipts(database, events)
    _assert_refused_no_writes(database, service, "replay_generation_changed")


def test_replay_refuses_missing_withdrawn_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_missing")


def test_replay_refuses_mismatched_withdrawn_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, event_id="a-different-event")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_missing_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_missing")


def test_replay_refuses_mismatched_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(database, events, reason="something_else")
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_malformed_json_in_withdrawn_receipt(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_raw_event(
        database,
        event_type="wake_delivery.withdrawn",
        aggregate_type="wake_delivery",
        aggregate_id=f"wake:{PROJECT_KEY}:{EVENT_ID}",
        payload_json="not valid json{",
    )
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_non_object_json_in_withdrawn_receipt(
    database: Database, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_raw_event(
        database,
        event_type="wake_delivery.withdrawn",
        aggregate_type="wake_delivery",
        aggregate_id=f"wake:{PROJECT_KEY}:{EVENT_ID}",
        payload_json="[1, 2, 3]",
    )
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_malformed_json_in_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_raw_event(
        database,
        event_type="worktree.writer_transferred",
        aggregate_type="worktree_lease",
        aggregate_id=LEASE_ID,
        payload_json="not valid json{",
    )
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_non_object_json_in_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_raw_event(
        database,
        event_type="worktree.writer_transferred",
        aggregate_type="worktree_lease",
        aggregate_id=LEASE_ID,
        payload_json="42",
    )
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


# --------------------------------------------------------------------------
# Idempotent replay: exact receipt schema/type enforcement -- a receipt
# is trusted only if its key set is EXACTLY right and every generation
# field is a genuine int, never inferred via `.get()` defaults or `==`
# --------------------------------------------------------------------------


def insert_withdrawn_receipt_missing_key(
    database: Database, events: EventStore, key: str
) -> None:
    payload = good_withdrawn_payload()
    del payload[key]
    insert_event(
        database,
        events,
        event_type="wake_delivery.withdrawn",
        aggregate_type="wake_delivery",
        aggregate_id=f"wake:{PROJECT_KEY}:{EVENT_ID}",
        payload=payload,
    )


def insert_transfer_receipt_missing_key(
    database: Database, events: EventStore, key: str
) -> None:
    payload = good_transfer_payload()
    del payload[key]
    insert_event(
        database,
        events,
        event_type="worktree.writer_transferred",
        aggregate_type="worktree_lease",
        aggregate_id=LEASE_ID,
        payload=payload,
    )


def test_replay_refuses_transfer_receipt_missing_a_null_valued_key(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    """``to_writer_ref`` is legitimately ``null`` in a genuine transfer
    receipt -- but the KEY must still be present. A ``.get()``-based
    check cannot tell "missing" from "present and null"; an explicit
    ``in`` check can and must.
    """

    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt_missing_key(database, events, "to_writer_ref")
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_withdrawn_receipt_missing_reason(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt_missing_key(database, events, "reason")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_transfer_receipt_missing_reason(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt_missing_key(database, events, "reason")
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_unexpected_key_in_withdrawn_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, unexpected_field="surprise")
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_unexpected_key_in_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(database, events, unexpected_field="surprise")
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_float_generation_in_withdrawn_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(
        database, events, writer_generation_after=float(WRITER_GENERATION + 1)
    )
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_float_generation_in_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(
        database, events, writer_generation=float(WRITER_GENERATION + 1)
    )
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_bool_generation_in_withdrawn_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    """``bool`` is a subclass of ``int`` in Python, so a naive ``==``
    check alone cannot be trusted to reject it; ``type(value) is int``
    must run first.
    """

    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events, expected_writer_generation=True)
    insert_transfer_receipt(database, events)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


def test_replay_refuses_bool_generation_in_transfer_receipt(
    database: Database, events: EventStore, service: CandidateWithdrawal
) -> None:
    seed_terminal_state(database)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(database, events, expected_writer_generation=True)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")


# --------------------------------------------------------------------------
# GitLaneHeadProbe: real git on a temporary repo with a bare remote, plus
# an argv-shape proof via a spy runner
# --------------------------------------------------------------------------


def _run_git(args: list[str], cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout


@pytest.fixture
def git_lane(tmp_path: Path) -> Path:
    """A real worktree with a real bare remote and one commit pushed."""

    remote_path = tmp_path / "remote.git"
    remote_path.mkdir()
    _run_git(["init", "--bare", "-b", "main"], remote_path)

    worktree_path = tmp_path / "worktree"
    worktree_path.mkdir()
    _run_git(["init", "-b", "main"], worktree_path)
    _run_git(["config", "user.email", "test@example.com"], worktree_path)
    _run_git(["config", "user.name", "Test"], worktree_path)
    (worktree_path / "README.md").write_text("hello\n")
    _run_git(["add", "."], worktree_path)
    _run_git(["commit", "-m", "initial"], worktree_path)
    _run_git(["remote", "add", "origin", str(remote_path)], worktree_path)
    _run_git(["push", "origin", "main"], worktree_path)
    return worktree_path


def test_git_probe_measures_a_real_clean_pushed_lane(git_lane: Path) -> None:
    probe = GitLaneHeadProbe()
    head = _run_git(["rev-parse", "HEAD"], git_lane).strip()

    measurement = probe.measure(str(git_lane), "main", "origin", str(git_lane))

    assert measurement.local_branch == "main"
    assert measurement.local_head == head
    assert measurement.remote_head == head
    assert measurement.tree_clean is True


def test_git_probe_detects_a_dirty_tree(git_lane: Path) -> None:
    (git_lane / "README.md").write_text("changed\n")
    probe = GitLaneHeadProbe()

    measurement = probe.measure(str(git_lane), "main", "origin", str(git_lane))

    assert measurement.tree_clean is False


def test_git_probe_refuses_option_like_remote_before_any_git_call(
    tmp_path: Path,
) -> None:
    probe = GitLaneHeadProbe()
    with pytest.raises(WithdrawalRefused) as excinfo:
        probe.measure(str(tmp_path), "main", "--upload-pack=x", str(tmp_path))
    assert excinfo.value.reason_code == "invalid_remote"


def test_git_probe_refuses_option_like_branch(tmp_path: Path) -> None:
    probe = GitLaneHeadProbe()
    with pytest.raises(WithdrawalRefused) as excinfo:
        probe.measure(str(tmp_path), "--force", "origin", str(tmp_path))
    assert excinfo.value.reason_code == "invalid_branch"


def test_git_probe_refuses_an_unconfigured_remote_name(git_lane: Path) -> None:
    probe = GitLaneHeadProbe()
    with pytest.raises(WithdrawalRefused) as excinfo:
        probe.measure(str(git_lane), "main", "not-a-configured-remote", str(git_lane))
    assert excinfo.value.reason_code == "invalid_remote"


def test_git_probe_refuses_a_subdirectory_path(git_lane: Path) -> None:
    subdir = git_lane / "subdir"
    subdir.mkdir()
    probe = GitLaneHeadProbe()
    with pytest.raises(WithdrawalRefused) as excinfo:
        probe.measure(str(subdir), "main", "origin", str(git_lane))
    assert excinfo.value.reason_code == "wrong_worktree"


def test_git_probe_refuses_an_unrelated_repository_with_no_matching_remote(
    tmp_path: Path, git_lane: Path
) -> None:
    """A completely different, independently-created repository passed as
    if it were the registered lease path. It IS a genuine worktree root of
    ITSELF (so the toplevel proof alone cannot distinguish it from a
    correctly-registered one), but it was never configured with the
    expected remote, so the remote-membership check catches the mix-up
    before the repository-identity proof is ever reached.
    """

    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    _run_git(["init", "-b", "main"], other_repo)
    _run_git(["config", "user.email", "test@example.com"], other_repo)
    _run_git(["config", "user.name", "Test"], other_repo)
    (other_repo / "file.txt").write_text("unrelated\n")
    _run_git(["add", "."], other_repo)
    _run_git(["commit", "-m", "unrelated"], other_repo)

    probe = GitLaneHeadProbe()
    with pytest.raises(WithdrawalRefused) as excinfo:
        probe.measure(str(other_repo), "main", "origin", str(git_lane))
    assert excinfo.value.reason_code == "invalid_remote"


def test_git_probe_refuses_a_swapped_repo_with_matching_remote_and_head(
    tmp_path: Path,
) -> None:
    """The exact bypass the git-common-dir proof exists to close (the
    coordinator's finding on the prior commit): an impostor repository,
    independently cloned from the SAME bare remote as the registered
    repository -- so it shares the same remote name, the same remote URL,
    the same branch name, and even the same HEAD SHA -- but its OWN
    separate ``.git``, so its common dir differs from the registered
    ``repo_path``'s. Every other check in this probe would pass; only the
    repository-identity proof catches it.
    """

    remote_path = tmp_path / "remote.git"
    remote_path.mkdir()
    _run_git(["init", "--bare", "-b", "main"], remote_path)

    genuine = tmp_path / "genuine"
    genuine.mkdir()
    _run_git(["init", "-b", "main"], genuine)
    _run_git(["config", "user.email", "test@example.com"], genuine)
    _run_git(["config", "user.name", "Test"], genuine)
    (genuine / "README.md").write_text("hello\n")
    _run_git(["add", "."], genuine)
    _run_git(["commit", "-m", "initial"], genuine)
    _run_git(["remote", "add", "origin", str(remote_path)], genuine)
    _run_git(["push", "origin", "main"], genuine)

    impostor = tmp_path / "impostor"
    _run_git(["clone", str(remote_path), str(impostor)], tmp_path)

    assert _run_git(["rev-parse", "HEAD"], impostor).strip() == _run_git(
        ["rev-parse", "HEAD"], genuine
    ).strip()
    assert _run_git(
        ["remote", "get-url", "origin"], impostor
    ).strip() == _run_git(["remote", "get-url", "origin"], genuine).strip()

    probe = GitLaneHeadProbe()
    with pytest.raises(WithdrawalRefused) as excinfo:
        probe.measure(str(impostor), "main", "origin", str(genuine))
    assert excinfo.value.reason_code == "wrong_repository"


def test_git_probe_refuses_a_remote_url_mismatch_via_spy() -> None:
    """Isolated via a spy runner: the lease path and the registered
    repo_path report the SAME git-common-dir (so the repository-identity
    proof alone would pass) but report DIFFERENT URLs for the identical
    remote NAME -- proving the URL binding is checked as its own,
    independent guard, before any network command.
    """

    class SpyRunner:
        def run(  # type: ignore[no-untyped-def]
            self, args, cwd, *, input=None, env=None
        ):
            cwd_str = str(cwd)
            if args == ("git", "remote"):
                return GitResult(0, "origin\n", "")
            if args == ("git", "rev-parse", "--show-toplevel"):
                return GitResult(0, f"{cwd}\n", "")
            if args == ("git", "rev-parse", "--git-common-dir"):
                # Both paths report the SAME shared common dir.
                return GitResult(0, "/shared/.git\n", "")
            if args == ("git", "remote", "get-url", "--", "origin"):
                url = (
                    "https://example.invalid/lease.git"
                    if cwd_str == "/lease"
                    else "https://example.invalid/repo.git"
                )
                return GitResult(0, f"{url}\n", "")
            raise AssertionError(f"unexpected call: {args} in {cwd}")

    probe = GitLaneHeadProbe(runner=SpyRunner())
    with pytest.raises(WithdrawalRefused) as excinfo:
        probe.measure("/lease", "main", "origin", "/repo")
    assert excinfo.value.reason_code == "remote_url_mismatch"


def test_git_probe_uses_the_exact_argv_shape_with_option_terminator() -> None:
    """Argv shape proof via a spy runner: ls-remote and remote get-url
    must place the remote after an explicit `--` option terminator, and
    every call is a fixed, exact argv vector. Uses ``path == repo_path``
    (a self-referential registration) so the repository-identity and
    remote-URL proofs trivially agree with themselves, keeping this test
    focused purely on argv shape.
    """

    calls: list[tuple[tuple[str, ...], Path]] = []
    local_sha = "a" * 40
    remote_sha = "b" * 40

    class SpyRunner:
        def run(  # type: ignore[no-untyped-def]
            self, args, cwd, *, input=None, env=None
        ):
            calls.append((args, cwd))
            responses = {
                ("git", "remote"): GitResult(0, "origin\n", ""),
                ("git", "rev-parse", "--show-toplevel"): GitResult(
                    0, f"{cwd}\n", ""
                ),
                ("git", "rev-parse", "--git-common-dir"): GitResult(
                    0, ".git\n", ""
                ),
                (
                    "git",
                    "remote",
                    "get-url",
                    "--",
                    "origin",
                ): GitResult(0, "https://example.invalid/repo.git\n", ""),
                ("git", "rev-parse", "--abbrev-ref", "HEAD"): GitResult(
                    0, "main\n", ""
                ),
                ("git", "rev-parse", "HEAD"): GitResult(0, f"{local_sha}\n", ""),
                (
                    "git",
                    "ls-remote",
                    "--exit-code",
                    "--",
                    "origin",
                    "refs/heads/main",
                ): GitResult(0, f"{remote_sha}\trefs/heads/main\n", ""),
                ("git", "status", "--porcelain"): GitResult(0, "", ""),
            }
            return responses[args]

    probe = GitLaneHeadProbe(runner=SpyRunner())
    measurement = probe.measure(
        "/some/lease/path", "main", "origin", "/some/lease/path"
    )

    assert measurement.local_branch == "main"
    assert measurement.local_head == local_sha
    assert measurement.remote_head == remote_sha
    assert measurement.tree_clean is True

    ls_remote_calls = [args for args, _ in calls if "ls-remote" in args]
    assert ls_remote_calls == [
        ("git", "ls-remote", "--exit-code", "--", "origin", "refs/heads/main")
    ]
    get_url_calls = {
        args
        for args, _ in calls
        if args[:2] == ("git", "remote") and len(args) > 2
    }
    assert get_url_calls == {("git", "remote", "get-url", "--", "origin")}


# --------------------------------------------------------------------------
# INFRA-518 (INFRA-400 slice 4): writer_role in either spelling
# --------------------------------------------------------------------------


def _transfer_payloads(database: Database) -> list[dict[str, object]]:
    return [
        json.loads(row["payload_json"])
        for row in database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'worktree.writer_transferred' ORDER BY rowid"
        ).fetchall()
    ]


@pytest.mark.parametrize(
    ("stored", "mint_legacy", "minted"),
    [
        # State A over a row a flipped (state B) binary wrote: rollback.
        ("reviewer", True, "fable"),
        # State B over a legacy row: the flip itself.
        ("sol", False, "builder"),
        ("reviewer", False, "builder"),
    ],
)
def test_withdraws_a_reviewer_lease_in_either_spelling(
    database: Database,
    service: CandidateWithdrawal,
    monkeypatch: pytest.MonkeyPatch,
    stored: str,
    mint_legacy: bool,
    minted: str,
) -> None:
    from hermes_orchestrator import writer_roles

    monkeypatch.setattr(
        writer_roles,
        "MINTED_WRITER_ROLES",
        dict(writer_roles.LEGACY_WRITER_SPELLINGS)
        if mint_legacy
        else {role: role for role in writer_roles.WRITER_ROLES},
    )
    seed(database, writer_role=stored)

    outcome = withdraw(service)

    assert outcome.kind == "withdrawn"
    lease = lease_row(database)
    assert lease["writer_role"] == minted
    assert lease["writer_generation"] == WRITER_GENERATION + 1
    [transfer] = _transfer_payloads(database)
    reviewer_minted = "sol" if mint_legacy else "reviewer"
    assert transfer["from_writer_role"] == reviewer_minted
    assert transfer["to_writer_role"] == minted

    # Replay reads back what this binary wrote -- and is a no-op.
    again = withdraw(service)
    assert again.kind == "already_reconciled"
    assert event_count(database, "worktree.writer_transferred") == 1


@pytest.mark.parametrize(
    ("lease_spelling", "from_role", "to_role"),
    [
        ("fable", "sol", "fable"),
        ("builder", "reviewer", "builder"),
        ("fable", "reviewer", "builder"),
        ("builder", "sol", "fable"),
    ],
)
def test_replay_accepts_an_immutable_receipt_in_either_spelling(
    database: Database,
    events: EventStore,
    service: CandidateWithdrawal,
    lease_spelling: str,
    from_role: str,
    to_role: str,
) -> None:
    """The 570 live ``worktree.writer_transferred`` payloads say ``sol`` ->
    ``fable`` and are never rewritten; a receipt a flipped binary wrote
    says ``reviewer`` -> ``builder``. Both prove the same withdrawal."""

    seed_terminal_state(database, writer_role=lease_spelling)
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(
        database, events, from_writer_role=from_role, to_writer_role=to_role
    )
    before = lease_row(database)

    outcome = withdraw(service)

    assert outcome.kind == "already_reconciled"
    assert outcome.writer_generation_after == WRITER_GENERATION + 1
    assert lease_row(database) == before


@pytest.mark.parametrize("to_role", ["reviewer", "sol"])
def test_replay_still_refuses_a_receipt_naming_the_wrong_role(
    database: Database,
    events: EventStore,
    service: CandidateWithdrawal,
    to_role: str,
) -> None:
    seed_terminal_state(database, writer_role="builder")
    insert_withdrawn_receipt(database, events)
    insert_transfer_receipt(database, events, to_writer_role=to_role)
    _assert_refused_no_writes(database, service, "replay_receipt_mismatch")
