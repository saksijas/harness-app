"""INFRA-364: ci-repair custody -- binding one open corrective pull
request to one exact UNRESOLVED CI lineage terminal of a settling
aggregate pull request.

Reproduces the PR2 production shape: aggregate #3605 is ``settling``
with three stacked members, and its lineage
(``ci_window.resolve_lineage``) follows a ``successful_successor``
binding to a terminal that is still ``unresolved`` -- a real CircleCI
failure the adapter has not yet classified terminally.
``AggregatePrCoordinator.designate``/``.release`` keep refusing exactly
as before, both before and after :class:`CiRepairCustody.begin` binds the
corrective PR #3615.

Every table this module touches is exercised through a disposable real
``Database`` and a real ``EventStore`` (via ``CiRepairCustody`` itself);
only GitHub is faked, and CI is never queried at all.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_repair_custody import (
    CODE_AGGREGATE_IDENTITY_MISMATCH,
    CODE_CONSUME_AUTHORIZATION_MISMATCH,
    CODE_CONSUME_NO_AUTHORIZATION,
    CODE_CONSUME_NOT_AUTHORIZED,
    CODE_CONSUME_NOT_FINALIZED,
    CODE_CONSUME_WRONG_BRANCH,
    CODE_CONSUME_WRONG_HEAD,
    CODE_CONSUME_WRONG_PR,
    CODE_CONSUME_WRONG_REPOSITORY,
    CODE_CORRECTIVE_IS_AGGREGATE,
    CODE_CORRECTIVE_PR_UNPROVEN,
    CODE_CUSTODY_CONFLICT,
    CODE_HEAD_DRIFT,
    CODE_HEAD_DRIFT_AFTER_REVIEW,
    CODE_HEAD_UNREVIEWED,
    CODE_INTENT_PENDING,
    CODE_LEDGER_CONFLICT,
    CODE_LINEAGE_FAILED_USE_CI_REPAIR,
    CODE_LINEAGE_MISMATCH,
    CODE_MEMBERS_STACKED,
    CODE_MERGE_INTENT_LIVE,
    CODE_MERGER_IDENTITY_MISMATCH,
    CODE_NO_LIVE_CUSTODY,
    CODE_STALE_CUSTODY_REVISION,
    CODE_UNKNOWN_PROJECT,
    CiRepairCustody,
    CiRepairCustodyRefused,
)
from hermes_orchestrator.ci_window import CiWindow
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import GitHubError, PullRequest
from hermes_orchestrator.merge import (
    AggregateMergeGate,
    AggregatePrConflict,
    AggregatePrCoordinator,
    CiStatusEvidence,
    MergeIntent,
    ProvenMerge,
    _digest,
)

NOW = datetime(2026, 9, 17, tzinfo=UTC)

#: A sentinel distinct from ``None`` -- ``_seed_merge_intent``'s
#: identity overrides default to "read from the live row", and ``None``
#: is itself a meaningful override (an intent with no bound founding
#: review at all).
_UNSET = object()

PROJECT = "pr2"
REPOSITORY = "acme/pr2"
INTEGRATION_BRANCH = "polysizer-refactor-2"

AGGREGATE_PR = 3605
AGGREGATE_BRANCH = "feature/1ALL-3276"
DESIGNATION_REV = 7

CORRECTIVE_PR = 3615
CORRECTIVE_BRANCH = "feature/1all-3283"

#: The live Merger identity (``reviewer_channels``, 0003/0009) every
#: ``begin`` call proves against.
MERGER_THREAD_ID = "thread-sol-repair"
MERGER_GENERATION = 4

#: The independent review id ``_seed_corrective_review`` records for the
#: corrective PR's live head -- deterministic so tests can assert on it
#: as ``founding_review_id``.
CORRECTIVE_REVIEW_ID = f"review:{PROJECT}:evt-corrective"

PROJECTS = {
    PROJECT: ProjectConfig(
        linear_team="pr2",
        repo_path=Path("/repo/pr2"),
        integration_branch=INTEGRATION_BRANCH,
        github_repo=REPOSITORY,
    )
}


def _sha(prefix: str) -> str:
    """A stable, distinct 40-character hex-shaped sha for ``prefix``."""

    return (prefix + "0" * 40)[:40]


CORRECTIVE_HEAD = _sha("365bdae9")
ORIGIN_SHA = _sha("2970b0ae")
SUCCESSOR_SHA = _sha("66118813")


def _corrective_pull(**overrides: Any) -> PullRequest:
    fields: dict[str, Any] = {
        "repository": REPOSITORY,
        "number": CORRECTIVE_PR,
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": None,
        "head_sha": CORRECTIVE_HEAD,
        "head_ref": CORRECTIVE_BRANCH,
        "head_repository": REPOSITORY,
        "base_ref": INTEGRATION_BRANCH,
        "base_repository": REPOSITORY,
    }
    fields.update(overrides)
    return PullRequest(**fields)


def _corrective_proven(**overrides: Any) -> ProvenMerge:
    fields: dict[str, Any] = {
        "project_key": PROJECT,
        "repository": REPOSITORY,
        "pr_number": CORRECTIVE_PR,
        "candidate_sha": CORRECTIVE_HEAD,
        "candidate_branch": CORRECTIVE_BRANCH,
        "merge_sha": _sha("c0rrective-merge"),
        "integration_branch": INTEGRATION_BRANCH,
        "relation": "reviewed_tree_equivalent",
    }
    fields.update(overrides)
    return ProvenMerge(**fields)


@dataclass
class FakeGithub:
    """Recording stand-in exposing only the read ``begin`` depends on."""

    full_pulls: dict[int, PullRequest] = field(default_factory=dict)

    def get_pull_request(self, repository: str, number: int) -> PullRequest:
        pull = self.full_pulls.get(number)
        if pull is None:
            raise GitHubError("GitHub pull-request read returned status 404")
        return pull


@dataclass
class FakeStatusPort:
    """A CI status port that must never be consulted by this module."""

    def check(self, project_slug: str, branch: str, merge_sha: str) -> Any:
        raise AssertionError("ci_repair_custody must never query CI")


class _UnusedGit:
    """An ``AncestryVerifier`` double the reproduction tests never call."""


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def github() -> FakeGithub:
    return FakeGithub()


@pytest.fixture
def window(database: Database) -> CiWindow:
    return CiWindow(database=database, status=FakeStatusPort(), now=lambda: NOW)


@pytest.fixture
def service(
    database: Database, github: FakeGithub, window: CiWindow
) -> CiRepairCustody:
    return CiRepairCustody(
        projects=PROJECTS,
        github=github,
        database=database,
        window=window,
        now=lambda: NOW,
    )


def _seed_aggregate(
    database: Database,
    *,
    pr_number: int = AGGREGATE_PR,
    designation_revision: int = DESIGNATION_REV,
    state: str = "settling",
    landed_merge_sha: str | None = ORIGIN_SHA,
    repository: str = REPOSITORY,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designation_revision, designated_at, designated_by, state, "
            "updated_at, landed_merge_sha, landed_combined_head_sha, "
            "landed_relation) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, "
            "?, ?, ?)",
            (
                PROJECT,
                repository,
                pr_number,
                AGGREGATE_BRANCH,
                INTEGRATION_BRANCH,
                landed_merge_sha or _sha("no-landed-head"),
                designation_revision,
                NOW.isoformat(),
                "operator",
                state,
                NOW.isoformat(),
                landed_merge_sha,
                landed_merge_sha,
                "reviewed_tree_equivalent" if landed_merge_sha else None,
            ),
        )


def _seed_members(
    database: Database, *, pr_number: int = AGGREGATE_PR, count: int = 3
) -> None:
    with database.transaction() as connection:
        for index in range(count):
            connection.execute(
                "INSERT INTO aggregate_stack_members(project_key, "
                "pr_number, candidate_sha, issue_id, review_id, "
                "stacked_head_sha, position, incorporation_kind, "
                "state, stacked_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'ancestor', 'stacked', "
                "?, ?)",
                (
                    PROJECT,
                    pr_number,
                    _sha(f"member-{index}"),
                    f"ENG-{index}",
                    f"review:{PROJECT}:evt-{index}",
                    _sha("combined-head"),
                    index,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )


def _seed_ledger(
    database: Database,
    *,
    origin_sha: str = ORIGIN_SHA,
    successor_sha: str = SUCCESSOR_SHA,
    successor_state: str = "unresolved",
) -> None:
    binding = json.dumps(
        {"kind": "successful_successor", "merge_sha": successor_sha},
        sort_keys=True,
        separators=(",", ":"),
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES (?, ?, ?, "
            "?, ?, ?, ?, 'corrected', NULL, NULL, ?, ?, ?)",
            (
                PROJECT,
                origin_sha,
                REPOSITORY,
                AGGREGATE_PR,
                INTEGRATION_BRANCH,
                _sha("origin-candidate"),
                AGGREGATE_BRANCH,
                binding,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES (?, ?, ?, "
            "?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?)",
            (
                PROJECT,
                successor_sha,
                REPOSITORY,
                9999,
                INTEGRATION_BRANCH,
                _sha("successor-candidate"),
                "feature/successor-attempt",
                successor_state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _seed_reviewer_channel(
    database: Database,
    *,
    thread_id: str = MERGER_THREAD_ID,
    generation: int = MERGER_GENERATION,
    state: str = "ready",
) -> None:
    """The durable, live Merger identity ``begin`` proves against --
    ``reviewer_channels`` (migrations 0003/0009), the exact row
    ``reviews.ReviewService._stale_settlement_reason`` reads."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, "
            "generation, state, integration_branch, heartbeat_enabled, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?)",
            (
                PROJECT,
                thread_id,
                generation,
                state,
                INTEGRATION_BRANCH,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _seed_corrective_review(
    database: Database,
    *,
    review_id: str = CORRECTIVE_REVIEW_ID,
    reviewed_sha: str = CORRECTIVE_HEAD,
    state: str = "approved",
    merge_sha: str | None = None,
    pr_number: int = CORRECTIVE_PR,
    branch: str = CORRECTIVE_BRANCH,
    repository: str = REPOSITORY,
    created_at: str = "2026-09-16T00:00:00+00:00",
) -> None:
    """The independent review authorizing the corrective PR's exact
    head -- the durable vocabulary
    ``AggregatePrCoordinator._bound_member_review`` reads
    (``state == 'approved'``, ``merge_sha IS NULL``)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, "
            "NULL, ?, ?)",
            (
                review_id,
                PROJECT,
                "ENG-3615",
                "evt-corrective",
                repository,
                branch,
                pr_number,
                reviewed_sha,
                state,
                merge_sha,
                created_at,
                created_at,
            ),
        )


def _ready(database: Database, github: FakeGithub) -> None:
    """Seed a settling aggregate, three stacked members, an unresolved
    lineage, a ready Merger channel, and an approved independent review
    of the corrective PR's live head, and make the corrective PR
    readable."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()


class _AlwaysSuccessStatus:
    """A CI status port answering ``success`` for every exact head --
    copies ``tests/test_merge.py``'s own double (read-only reference)."""

    def check(self, project_slug: str, branch: str, merge_sha: str) -> CiCheck:
        return CiCheck(outcome="success", reason="every workflow succeeded")


def _finalize_repair_custody(
    database: Database,
    github: FakeGithub,
    *,
    pr_number: int = CORRECTIVE_PR,
    expected_revision: int = 1,
) -> Any:
    """Bring the LIVE repair custody row to ``'finalizing'`` through the
    real production transition (``AggregatePrCoordinator.finalize``),
    exactly what the founder's own review settlement requires before its
    merge may be gated or landed -- the SAME shared coordinator
    ``tests/test_merge.py``'s ``prepare``/``stack``/``finalize``/gate
    cycle for a repair row already exercises."""

    coordinator = AggregatePrCoordinator(
        projects=PROJECTS, github=github, git=_UnusedGit(), database=database
    )
    return coordinator.finalize(
        PROJECT, pr_number=pr_number, expected_revision=expected_revision
    )


def _record_repair_landing(
    database: Database,
    *,
    pr_number: int = CORRECTIVE_PR,
    merge_sha: str,
    combined_head_sha: str,
    relation: str = "reviewed_tree_equivalent",
) -> None:
    """The durable landing fact ``ReviewService._record_repair_landing``
    writes once the founder's own review settlement PROVES the merge --
    guarded, exactly as that production write is, on ``state =
    'finalizing'`` so it is a no-op against any other state."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET landed_merge_sha = ?, "
            "landed_combined_head_sha = ?, landed_relation = ?, "
            "updated_at = ? WHERE project_key = ? AND pr_number = ? AND "
            "state = 'finalizing'",
            (
                merge_sha,
                combined_head_sha,
                relation,
                NOW.isoformat(),
                PROJECT,
                pr_number,
            ),
        )


def _seed_merge_intent(
    database: Database,
    *,
    pr_number: int = CORRECTIVE_PR,
    merge_sha: str | None,
    combined_head_sha: str,
    state: str = "landed",
    intent_suffix: str = "",
    founding_review_id: str | Any = _UNSET,
    founding_candidate_sha: str | Any = _UNSET,
    custody_id: str | Any = _UNSET,
    designation_revision: int | Any = _UNSET,
    aggregate_revision: int | Any = _UNSET,
    receipt_merge_sha: str | Any = _UNSET,
) -> None:
    """INFRA-375 correction 183f12dd (packet 1), extended by correction
    da7d3bf4: insert one ``aggregate_merge_intents`` row (``merge.
    AggregateMergeGate``) -- the durable authorization
    ``consume_landed_in`` now requires. ``founding_review_id``/
    ``founding_candidate_sha``/``custody_id``/``designation_revision``/
    ``aggregate_revision`` default to whatever the LIVE custody row
    itself currently carries (read fresh, so a matching row always
    agrees with the row's actual identity after
    ``_finalize_repair_custody`` ran); passing any of them explicitly
    seeds a MISMATCHED authorization instead -- a foreign custody
    attempt, a foreign founding candidate or a stale revision.
    ``candidate_digest`` is always computed the SAME way
    ``AggregateMergeGate._candidate_set_in`` does (production has no
    ``aggregate_stack_members`` rows under a repair PR's own
    ``pr_number``, so this is just the resolved founding candidate
    alone), never a placeholder literal, so a test that overrides
    ``founding_candidate_sha`` alone still seeds a self-consistent row.
    ``receipt_merge_sha`` defaults to ``merge_sha`` (what
    ``AggregateMergeGate.record_receipt``/``verify_landed`` always write
    together); passing it explicitly seeds a receipt whose OWN payload
    disagrees with the ``merge_sha`` column."""

    with database.transaction() as connection:
        row = connection.execute(
            "SELECT custody_id, repository, founding_review_id, "
            "founding_candidate_sha, custody_revision, revision FROM "
            "ci_repair_custody WHERE project_key = ? AND pr_number = ? "
            "AND state IN ('accepting', 'finalizing')",
            (PROJECT, pr_number),
        ).fetchone()
        assert row is not None
        resolved_custody_id = (
            str(row["custody_id"]) if custody_id is _UNSET else custody_id
        )
        resolved_review_id = (
            row["founding_review_id"]
            if founding_review_id is _UNSET
            else founding_review_id
        )
        resolved_founding_candidate_sha = (
            row["founding_candidate_sha"]
            if founding_candidate_sha is _UNSET
            else founding_candidate_sha
        )
        resolved_designation_revision = (
            int(row["custody_revision"])
            if designation_revision is _UNSET
            else designation_revision
        )
        resolved_aggregate_revision = (
            int(row["revision"]) if aggregate_revision is _UNSET else aggregate_revision
        )
        resolved_receipt_merge_sha = (
            merge_sha if receipt_merge_sha is _UNSET else receipt_merge_sha
        )
        candidates = {resolved_founding_candidate_sha} if (
            resolved_founding_candidate_sha
        ) else set()
        candidate_digest = _digest("candidates", sorted(candidates))
        stamp = NOW.isoformat()
        connection.execute(
            "INSERT INTO aggregate_merge_intents(project_key, pr_number, "
            "intent_id, repository, founding_review_id, "
            "founding_candidate_sha, combined_head_sha, "
            "designation_revision, aggregate_revision, candidate_digest, "
            "evidence_digest, binding_json, state, merge_sha, "
            "receipt_json, custody_id, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'digest', '[]', ?, ?, ?, ?, "
            "?, ?)",
            (
                PROJECT,
                pr_number,
                f"intent-{pr_number}-{intent_suffix or merge_sha or state}",
                str(row["repository"]),
                resolved_review_id,
                resolved_founding_candidate_sha,
                combined_head_sha,
                resolved_designation_revision,
                resolved_aggregate_revision,
                candidate_digest,
                state,
                merge_sha,
                json.dumps({"merge_sha": resolved_receipt_merge_sha}),
                resolved_custody_id,
                stamp,
                stamp,
            ),
        )


def _seed_matching_merge_intent(
    database: Database,
    *,
    pr_number: int = CORRECTIVE_PR,
    merge_sha: str,
    combined_head_sha: str,
) -> None:
    """This is exactly what ``ReviewService._drive_merge``'s
    ``AggregateMergeGate.prove``/``.consume``/``.record_receipt`` cycle
    leaves behind in production for a gated project's founding repair
    merge before ``ci-repair-merged`` ever runs."""

    _seed_merge_intent(
        database,
        pr_number=pr_number,
        merge_sha=merge_sha,
        combined_head_sha=combined_head_sha,
    )


def _finalize_and_land(
    database: Database,
    github: FakeGithub,
    *,
    pr_number: int = CORRECTIVE_PR,
    expected_revision: int = 1,
    head_sha: str = CORRECTIVE_HEAD,
    merge_sha: str,
) -> None:
    """INFRA-375 packet 3: the two durable facts ``consume_landed_in``
    now requires before it may consume custody -- finalize (authorizes
    ``head_sha`` as the exact combined head) then a proven landing at
    ``merge_sha`` for that same head. INFRA-375 correction 183f12dd
    (packet 1) added a third: the matching ``aggregate_merge_intents``
    authorization for this exact custody attempt (see
    :func:`_seed_matching_merge_intent`)."""

    _finalize_repair_custody(
        database, github, pr_number=pr_number, expected_revision=expected_revision
    )
    _record_repair_landing(
        database, pr_number=pr_number, merge_sha=merge_sha, combined_head_sha=head_sha
    )
    _seed_matching_merge_intent(
        database,
        pr_number=pr_number,
        merge_sha=merge_sha,
        combined_head_sha=head_sha,
    )


def _begin_kwargs(**overrides: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "project_key": PROJECT,
        "pr_number": CORRECTIVE_PR,
        "expected_head": CORRECTIVE_HEAD,
        "aggregate_pr_number": AGGREGATE_PR,
        "expected_aggregate_designation_revision": DESIGNATION_REV,
        "unresolved_merge_sha": SUCCESSOR_SHA,
        "expected_merger_thread_id": MERGER_THREAD_ID,
        "expected_merger_generation": MERGER_GENERATION,
        "by": "merger",
    }
    kwargs.update(overrides)
    return kwargs


def _counts(database: Database) -> dict[str, int]:
    tables = (
        "ci_repair_custody",
        "events",
        "aggregate_pull_requests",
        "aggregate_stack_members",
        "ci_merge_ledger",
    )
    return {
        table: int(database.scalar(f"SELECT COUNT(*) FROM {table}")) for table in tables
    }


#: Every table a ``begin`` call can read or write -- the whole-table,
#: whole-row snapshot the coordinator's acceptance boundary requires for
#: each refusal proof (never a row count alone).
_BEGIN_SNAPSHOT_TABLES = (
    "ci_repair_custody",
    "aggregate_pull_requests",
    "aggregate_stack_members",
    "ci_merge_ledger",
    "reviews",
    "events",
)


def _whole_table_snapshots(database: Database) -> dict[str, list[tuple[Any, ...]]]:
    return {
        table: [
            tuple(row)
            for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
        ]
        for table in _BEGIN_SNAPSHOT_TABLES
    }


def _aggregate_row(database: Database) -> dict[str, Any]:
    row = database.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = ?",
        (PROJECT,),
    ).fetchone()
    return dict(row)


def _custody_row(
    database: Database, pr_number: int = CORRECTIVE_PR
) -> dict[str, Any] | None:
    """The LIVE row for ``pr_number`` -- never "the" row by position, now
    that a project can carry more than one row per pull request over
    time (see :meth:`CiRepairCustody.history`)."""

    placeholders = ", ".join("?" for _ in ("accepting", "finalizing"))
    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
        f"pr_number = ? AND state IN ({placeholders})",
        (PROJECT, pr_number, "accepting", "finalizing"),
    ).fetchone()
    return None if row is None else dict(row)


def _custody_row_by_id(database: Database, custody_id: str) -> dict[str, Any] | None:
    """One exact custody row by its own attempt identity."""

    row = database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = ? AND "
        "custody_id = ?",
        (PROJECT, custody_id),
    ).fetchone()
    return None if row is None else dict(row)


def _assert_begin_refused(
    service: CiRepairCustody,
    database: Database,
    kwargs: dict[str, Any],
    code: str,
) -> None:
    before = _whole_table_snapshots(database)
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.begin(**kwargs)
    assert excinfo.value.code == code
    assert _whole_table_snapshots(database) == before


# --- (1) reproduction: designate/release still refuse, before AND after --


def test_designate_and_release_still_refuse_before_and_after_begin(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    coordinator = AggregatePrCoordinator(
        projects=PROJECTS, github=github, git=_UnusedGit(), database=database
    )
    with pytest.raises(AggregatePrConflict):
        coordinator.designate(PROJECT, CORRECTIVE_PR, by="operator")
    with pytest.raises(AggregatePrConflict):
        coordinator.release(PROJECT)
    before = _aggregate_row(database)

    record = service.begin(**_begin_kwargs())
    assert record.state == "accepting"
    assert record.replayed is False

    with pytest.raises(AggregatePrConflict):
        coordinator.designate(PROJECT, CORRECTIVE_PR, by="operator")
    with pytest.raises(AggregatePrConflict):
        coordinator.release(PROJECT)
    assert _aggregate_row(database) == before


# --- (2) begin success: exactly one row, one event, whole-row asserts ----


def test_begin_binds_exactly_one_row_and_one_event(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())

    row = _custody_row(database)
    assert row is not None
    custody_id = row.pop("custody_id")
    assert isinstance(custody_id, str)
    assert len(custody_id) == 32
    bytes.fromhex(custody_id)  # lower hex of 16 random bytes
    assert row == {
        "project_key": PROJECT,
        "repository": REPOSITORY,
        "pr_number": CORRECTIVE_PR,
        "branch": CORRECTIVE_BRANCH,
        "base_branch": INTEGRATION_BRANCH,
        "head_sha": CORRECTIVE_HEAD,
        "revision": 1,
        "custody_revision": 1,
        "aggregate_pr_number": AGGREGATE_PR,
        "aggregate_designation_revision": DESIGNATION_REV,
        "origin_merge_sha": ORIGIN_SHA,
        "unresolved_merge_sha": SUCCESSOR_SHA,
        "lineage_chain_json": json.dumps(
            [ORIGIN_SHA, SUCCESSOR_SHA], separators=(",", ":")
        ),
        "state": "accepting",
        "founding_review_id": CORRECTIVE_REVIEW_ID,
        "founding_candidate_sha": CORRECTIVE_HEAD,
        "finalized_head_sha": None,
        "merger_thread_id": MERGER_THREAD_ID,
        "merger_generation": MERGER_GENERATION,
        "intent_state": "none",
        "intent_prior_head_sha": None,
        "intent_head_sha": None,
        "intent_candidate_sha": None,
        "intent_review_id": None,
        "intent_renewed_review_id": None,
        "intent_created_at": None,
        "landed_merge_sha": None,
        "landed_combined_head_sha": None,
        "landed_relation": None,
        "consumed_corrective_merge_sha": None,
        "bound_at": NOW.isoformat(),
        "bound_by": "merger",
        "updated_at": NOW.isoformat(),
        # INFRA-375: NULL for the ordinary unresolved-origin custody --
        # only set when ``begin`` bound against a failed-plus-escalated
        # origin instead.
        "escalated_wake_merge_sha": None,
    }

    events = database.execute(
        "SELECT event_type, aggregate_type, aggregate_id, payload_json FROM events"
    ).fetchall()
    assert len(events) == 1
    (event,) = events
    assert event["event_type"] == "ci_repair_custody.bound"
    assert event["aggregate_type"] == "ci_repair_custody"
    assert event["aggregate_id"] == f"{PROJECT}:{CORRECTIVE_PR}:{custody_id}"
    payload = json.loads(event["payload_json"])
    assert payload["custody_id"] == custody_id
    assert payload["unresolved_merge_sha"] == SUCCESSOR_SHA
    assert payload["origin_merge_sha"] == ORIGIN_SHA
    assert payload["lineage_chain"] == [ORIGIN_SHA, SUCCESSOR_SHA]
    assert payload["aggregate_pr_number"] == AGGREGATE_PR
    assert payload["aggregate_designation_revision"] == DESIGNATION_REV
    assert payload["founding_review_id"] == CORRECTIVE_REVIEW_ID
    assert payload["merger_thread_id"] == MERGER_THREAD_ID
    assert payload["merger_generation"] == MERGER_GENERATION


# --- (3) identical replay is zero writes ----------------------------------


def test_begin_replay_is_zero_writes(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    first = service.begin(**_begin_kwargs())
    before = _counts(database)

    second = service.begin(**_begin_kwargs())

    assert second.replayed is True
    assert second.bound_at == first.bound_at
    assert second.custody_revision == first.custody_revision
    assert _counts(database) == before


# --- replay never bypasses a guard: every authority is re-checked ----------


def test_begin_replay_refuses_after_the_merger_generation_rotates(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A successful ``begin`` followed by a Merger rotation: a replay of
    the ORIGINAL inputs (identical pr_number/head/aggregate/lineage) must
    re-prove (a) against CURRENT durable state, not reuse the judgement
    the first call made -- it refuses, exactly like a fresh conflicting
    call, with zero writes."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET generation = ? "
            "WHERE project_key = ?",
            (MERGER_GENERATION + 1, PROJECT),
        )
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_MERGER_IDENTITY_MISMATCH
    )


def test_begin_replay_refuses_after_the_aggregate_designation_revision_changes(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A successful ``begin`` followed by a re-designation (the
    aggregate's ``designation_revision`` advances): a replay naming the
    ORIGINAL revision refuses rather than silently reusing the live
    custody row's original authorization."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET designation_revision = "
            "designation_revision + 1 WHERE project_key = ?",
            (PROJECT,),
        )
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_AGGREGATE_IDENTITY_MISMATCH
    )


def test_begin_replay_refuses_after_the_review_is_superseded(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A successful ``begin`` followed by its founding review being
    superseded (no longer ``approved``): a replay of the identical
    original inputs must re-prove (b) too, not just (a)/(c)."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'corrections_required' "
            "WHERE review_id = ?",
            (CORRECTIVE_REVIEW_ID,),
        )
    _assert_begin_refused(service, database, _begin_kwargs(), CODE_HEAD_UNREVIEWED)


# --- (4) each refusal, zero writes ----------------------------------------


def test_begin_refuses_unknown_project(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    _assert_begin_refused(
        service, database, _begin_kwargs(project_key="ghost"), CODE_UNKNOWN_PROJECT
    )


def test_begin_refuses_when_corrective_is_the_aggregate(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    _assert_begin_refused(
        service,
        database,
        _begin_kwargs(pr_number=AGGREGATE_PR),
        CODE_CORRECTIVE_IS_AGGREGATE,
    )


def test_begin_refuses_closed_corrective_pull_request(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(state="closed")
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_CORRECTIVE_PR_UNPROVEN
    )


def test_begin_refuses_draft_corrective_pull_request(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(draft=True)
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_CORRECTIVE_PR_UNPROVEN
    )


def test_begin_refuses_foreign_head_repository(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(head_repository="someone/fork")
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_CORRECTIVE_PR_UNPROVEN
    )


def test_begin_refuses_base_not_the_integration_branch(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(base_ref="main")
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_CORRECTIVE_PR_UNPROVEN
    )


def test_begin_refuses_head_drift(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(head_sha=_sha("drifted"))
    _assert_begin_refused(service, database, _begin_kwargs(), CODE_HEAD_DRIFT)


# --- (a) Merger identity, (b) independent review: the coordinator's
# mandatory acceptance boundary ---------------------------------------------


def test_begin_refuses_with_no_reviewer_channel_at_all(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(a) no live Merger exists at all: zero ``reviewer_channels`` rows."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_MERGER_IDENTITY_MISMATCH
    )


def test_begin_refuses_a_not_ready_reviewer_channel(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(a) a channel exists for the project but is not ``'ready'`` --
    ``configuring``/``uncertain``/etc. is "no live Merger", not a match."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database, state="configuring")
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_MERGER_IDENTITY_MISMATCH
    )


def test_begin_refuses_a_different_merger_thread(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(a) the live channel is ready, but under a DIFFERENT thread id
    than the caller expected."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database, thread_id="thread-someone-else")
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_MERGER_IDENTITY_MISMATCH
    )


def test_begin_refuses_a_stale_merger_generation(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(a) the live channel names the right thread but a NEWER
    generation than the caller expected -- a rotation the caller has not
    observed yet."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database, generation=MERGER_GENERATION + 1)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_MERGER_IDENTITY_MISMATCH
    )


def test_begin_refuses_when_the_corrective_head_has_no_review_at_all(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(b) zero ``reviews`` rows exist for this pull request."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_HEAD_UNREVIEWED
    )


def test_begin_refuses_when_the_only_review_is_not_approved(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(b) a review row exists for the exact live head, but its verdict
    is not ``'approved'`` -- ``corrections_required``, ``blocked``, or
    any other non-approving state is never independent authorization."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database, state="corrections_required")
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_HEAD_UNREVIEWED
    )


def test_begin_refuses_when_the_only_approved_review_is_already_merged(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(b) an ``approved`` review with a non-NULL ``merge_sha`` already
    landed through its own path; it can never authorize a FRESH custody
    binding -- the durable vocabulary
    ``AggregatePrCoordinator._bound_member_review`` reads."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database, merge_sha=_sha("already-landed"))
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_HEAD_UNREVIEWED
    )


def test_begin_refuses_head_drift_after_review(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(b) an approved, unmerged review exists for this pull request, but
    for an OLDER sha -- the live head has since moved and is not yet
    independently reviewed."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database, reviewed_sha=_sha("stale-reviewed-head"))
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_HEAD_DRIFT_AFTER_REVIEW
    )


def test_begin_refuses_with_no_aggregate_row(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    # Merger identity and review authority both hold; only the aggregate
    # itself is missing -- isolates the (c) proof from (a) and (b).
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_AGGREGATE_IDENTITY_MISMATCH
    )


def test_begin_refuses_stale_aggregate_designation_revision(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    _assert_begin_refused(
        service,
        database,
        _begin_kwargs(expected_aggregate_designation_revision=DESIGNATION_REV + 1),
        CODE_AGGREGATE_IDENTITY_MISMATCH,
    )


def test_begin_refuses_aggregate_not_settling(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _seed_aggregate(database, state="accepting")
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_AGGREGATE_IDENTITY_MISMATCH
    )


def test_begin_refuses_aggregate_foreign_repository(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(c) designation identity: the aggregate row's OWN repository must
    be the project's, never a foreign one, even with an otherwise exact
    pr_number/designation_revision/state match."""

    _seed_aggregate(database, repository="someone/fork")
    _seed_members(database)
    _seed_ledger(database)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_AGGREGATE_IDENTITY_MISMATCH
    )


def test_begin_refuses_lineage_mismatch(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database, successor_state="resolved")
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(service, database, _begin_kwargs(), CODE_LINEAGE_MISMATCH)


def test_begin_refuses_failed_lineage_with_the_dedicated_code(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """(8) the unresolved-vs-failed distinction: a FAILED terminal must
    use the existing CI repair path, not corrective custody."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database, successor_state="failed")
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_LINEAGE_FAILED_USE_CI_REPAIR
    )


def _seed_wake(
    database: Database, *, merge_sha: str, state: str = "escalated"
) -> None:
    """A minimal ``ci_repair_wakes`` row -- INFRA-375's failed-plus-
    escalated ``begin`` acceptance reads only ``(project_key, merge_sha,
    state)``, so every other column is filler."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_repair_wakes(project_key, merge_sha, "
            "repository, pr_number, candidate_branch, candidate_sha, "
            "packet_json, state, attempts, created_at, updated_at) "
            "VALUES (?, ?, ?, 9999, 'feature/successor-attempt', ?, "
            "'{}', ?, 0, ?, ?)",
            (
                PROJECT,
                merge_sha,
                REPOSITORY,
                _sha("successor-candidate"),
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def test_begin_accepts_a_failed_plus_escalated_origin(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """INFRA-375: a FAILED terminal whose ``ci_repair_wakes`` row has been
    ESCALATED is exactly the shape custody now binds -- automatic repair
    delivery gave up, so the durable custody row is the corrective's
    identity going forward. ``escalated_wake_merge_sha`` records it."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database, successor_state="failed")
    _seed_wake(database, merge_sha=SUCCESSOR_SHA)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()

    record = service.begin(**_begin_kwargs())

    assert record.state == "accepting"
    assert record.replayed is False
    assert record.unresolved_merge_sha == SUCCESSOR_SHA
    assert record.escalated_wake_merge_sha == SUCCESSOR_SHA


def test_begin_on_a_failed_plus_escalated_origin_is_replay_idempotent(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database, successor_state="failed")
    _seed_wake(database, merge_sha=SUCCESSOR_SHA)
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()

    first = service.begin(**_begin_kwargs())
    before = _whole_table_snapshots(database)

    replayed = service.begin(**_begin_kwargs())

    assert replayed.replayed is True
    assert replayed.custody_id == first.custody_id
    assert replayed.escalated_wake_merge_sha == SUCCESSOR_SHA
    assert _whole_table_snapshots(database) == before


def test_begin_refuses_a_failed_origin_whose_wake_is_not_escalated(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A failed terminal with a merely 'pending' (never escalated) wake
    still refuses through the dedicated code -- only an ESCALATED wake
    changes the outcome."""

    _seed_aggregate(database)
    _seed_members(database)
    _seed_ledger(database, successor_state="failed")
    _seed_wake(database, merge_sha=SUCCESSOR_SHA, state="pending")
    _seed_reviewer_channel(database)
    _seed_corrective_review(database)
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull()
    _assert_begin_refused(
        service, database, _begin_kwargs(), CODE_LINEAGE_FAILED_USE_CI_REPAIR
    )


def test_begin_refuses_ledger_conflict(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES (?, ?, ?, "
            "?, ?, ?, ?, 'unresolved', NULL, NULL, NULL, ?, ?)",
            (
                PROJECT,
                _sha("already-merged"),
                REPOSITORY,
                CORRECTIVE_PR,
                INTEGRATION_BRANCH,
                _sha("some-candidate"),
                CORRECTIVE_BRANCH,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    _assert_begin_refused(service, database, _begin_kwargs(), CODE_LEDGER_CONFLICT)


# --- (5) conflicting second custody ---------------------------------------


def test_begin_refuses_conflicting_second_custody_for_a_different_pr(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    other_pr = 3616
    other_head = _sha("other-corrective")
    github.full_pulls[other_pr] = _corrective_pull(
        number=other_pr, head_sha=other_head, head_ref="feature/other-fix"
    )
    # An independent review authorizes the SECOND pull request's head too
    # -- the conflict below is about custody exclusivity, not (b).
    _seed_corrective_review(
        database,
        review_id=f"review:{PROJECT}:evt-other",
        reviewed_sha=other_head,
        pr_number=other_pr,
        branch="feature/other-fix",
    )
    _assert_begin_refused(
        service,
        database,
        _begin_kwargs(pr_number=other_pr, expected_head=other_head),
        CODE_CUSTODY_CONFLICT,
    )


def test_begin_refuses_conflicting_second_custody_same_pr_different_head(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    moved_head = _sha("moved-corrective")
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(head_sha=moved_head)
    # An independent review authorizes the MOVED head too -- the conflict
    # below is about the already-live custody row, not (b).
    _seed_corrective_review(
        database,
        review_id=f"review:{PROJECT}:evt-moved",
        reviewed_sha=moved_head,
        created_at="2026-09-16T01:00:00+00:00",
    )
    _assert_begin_refused(
        service,
        database,
        _begin_kwargs(expected_head=moved_head),
        CODE_CUSTODY_CONFLICT,
    )


# --- (6) consume_landed_in -------------------------------------------------


def test_consume_landed_in_refuses_with_no_live_row(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    corrective = _corrective_proven()
    before = _counts(database)
    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_NO_LIVE_CUSTODY
    assert _counts(database) == before


def test_consume_landed_in_success_and_replay(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    # INFRA-375 packet 3: consuming now requires the row to be FINALIZED
    # at exactly the corrective's head, with a proven landing at exactly
    # its merge sha -- the two durable facts the founder's own review
    # settlement (finalize, then ``_record_repair_landing``) leaves
    # behind before ``consume_landed_in`` may ever run.
    _finalize_and_land(database, github, merge_sha=corrective.merge_sha)

    with database.transaction() as connection:
        consumed = service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert consumed.state == "consumed"
    assert consumed.consumed_corrective_merge_sha == corrective.merge_sha
    assert consumed.custody_revision == 2
    assert consumed.replayed is False
    events = database.execute(
        "SELECT event_type FROM events ORDER BY sequence"
    ).fetchall()
    assert [row["event_type"] for row in events] == [
        "ci_repair_custody.bound",
        "ci_repair_custody.consumed",
    ]

    before = _counts(database)
    with database.transaction() as connection:
        replay = service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert replay.replayed is True
    assert replay.custody_revision == 2
    assert replay.consumed_corrective_merge_sha == corrective.merge_sha
    assert _counts(database) == before


def test_consume_landed_in_refuses_wrong_pr(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    before = _custody_row(database)
    corrective = _corrective_proven(pr_number=9998)
    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_WRONG_PR
    assert _custody_row(database) == before


def test_consume_landed_in_refuses_wrong_repository(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    before = _custody_row(database)
    corrective = _corrective_proven(repository="someone/fork")
    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_WRONG_REPOSITORY
    assert _custody_row(database) == before


def test_consume_landed_in_refuses_wrong_branch(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    before = _custody_row(database)
    corrective = _corrective_proven(candidate_branch="feature/other-branch")
    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_WRONG_BRANCH
    assert _custody_row(database) == before


def test_consume_landed_in_refuses_wrong_head(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    _finalize_and_land(database, github, merge_sha=_corrective_proven().merge_sha)
    before = _custody_row(database)
    corrective = _corrective_proven(candidate_sha=_sha("wrong-head"))
    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_WRONG_HEAD
    assert _custody_row(database) == before


# --- (6b) INFRA-375 packet 3: consume requires FINALIZED state and a --------
# --- proven landing -- no fallback to the bare, never-authorized head ------


def test_consume_landed_in_refuses_an_accepting_never_finalized_row(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A live custody row that ``AggregatePrCoordinator.finalize`` has
    never touched (still ``'accepting'``, ``finalized_head_sha IS
    NULL``) has no authorized head at all -- exposing its bare
    ``head_sha`` as externally merged must never consume it. This is the
    exact PR3 defect: before this fix, ``consume_landed_in`` fell back to
    ``head_sha`` and consumed custody with no prepare/finalize or proven
    landing behind it at all."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    live = _custody_row(database)
    assert live is not None
    assert live["state"] == "accepting"
    assert live["finalized_head_sha"] is None
    before = live
    corrective = _corrective_proven()

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_NOT_FINALIZED
    assert _custody_row(database) == before


def test_consume_landed_in_refuses_a_finalized_row_with_no_proven_landing(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """Finalized at exactly the corrective's head, but no review
    settlement has ever proven a landing for it
    (``landed_merge_sha``/``landed_combined_head_sha`` still ``NULL``):
    an externally-reported merge sha alone is never a substitute for
    that proof."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    _finalize_repair_custody(database, github)
    before = _custody_row(database)
    assert before is not None
    assert before["state"] == "finalizing"
    assert before["landed_merge_sha"] is None
    corrective = _corrective_proven()

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_NOT_AUTHORIZED
    assert _custody_row(database) == before


def test_consume_landed_in_refuses_a_finalized_row_with_a_mismatched_landed_merge_sha(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """Finalized at the corrective's head, and SOME landing is proven --
    but at a DIFFERENT merge sha than this call claims. A genuinely
    mismatched (or forged) merge sha never rides on an unrelated proven
    landing."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    proven_merge_sha = _sha("the-actually-proven-merge")
    _finalize_and_land(database, github, merge_sha=proven_merge_sha)
    before = _custody_row(database)
    corrective = _corrective_proven(merge_sha=_sha("a-different-claimed-merge"))
    assert corrective.merge_sha != proven_merge_sha

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_NOT_AUTHORIZED
    assert _custody_row(database) == before


def test_consume_landed_in_refuses_with_no_matching_merge_intent(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """INFRA-375 correction 183f12dd (packet 1): the finalized row's OWN
    ``landed_merge_sha``/``landed_combined_head_sha`` columns agree with
    the reported merge, but no ``aggregate_merge_intents`` row exists AT
    ALL for this pull request -- the mutable landing-summary columns
    alone are never a substitute for the durable merge-authorization
    identity that actually crossed the GitHub boundary."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_repair_custody(database, github)
    _record_repair_landing(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
    )
    before = _whole_table_snapshots(database)
    before_counts = _counts(database)

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_NO_AUTHORIZATION
    assert _whole_table_snapshots(database) == before
    assert _counts(database) == before_counts


def test_consume_landed_in_refuses_a_merge_intent_naming_a_foreign_custody_attempt(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A ``'landed'`` intent exists for this exact pull request, head and
    merge sha -- but it was bound to a DIFFERENT founding review than
    the one THIS live custody attempt is bound to (a stale intent left
    behind by a prior ``begin``/``abandon``/``begin`` cycle for the same
    PR, or a foreign one). A foreign custody attempt's authorization
    never proves THIS attempt's landing."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_repair_custody(database, github)
    _record_repair_landing(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
    )
    _seed_merge_intent(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
        founding_review_id="review:pr2:evt-a-different-founding-review",
        intent_suffix="foreign",
    )
    before = _whole_table_snapshots(database)
    before_counts = _counts(database)

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _whole_table_snapshots(database) == before
    assert _counts(database) == before_counts


def test_consume_landed_in_refuses_a_merge_intent_naming_a_foreign_custody_id(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """INFRA-375 correction da7d3bf4: the SAME shape as a foreign custody
    attempt, but this time ``founding_review_id`` (and every other
    identity) matches exactly -- only ``custody_id`` names a foreign
    attempt. This is exactly what an abandon-then-rebegin under the
    identical approved review (nothing about the review need change)
    leaves behind: a fresh ``custody_id`` with ``custody_revision`` reset
    to 1, so the founding review alone could never tell the two attempts
    apart."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_repair_custody(database, github)
    _record_repair_landing(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
    )
    _seed_merge_intent(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
        custody_id="a-foreign-custody-attempt-id",
        intent_suffix="foreign-custody-id",
    )
    before = _whole_table_snapshots(database)
    before_counts = _counts(database)

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _whole_table_snapshots(database) == before
    assert _counts(database) == before_counts


def test_consume_landed_in_refuses_a_merge_intent_with_a_foreign_founding_candidate(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """INFRA-375 correction da7d3bf4: ``custody_id`` and
    ``founding_review_id`` both match this exact custody attempt, but
    ``founding_candidate_sha`` (and so ``candidate_digest``) names a
    DIFFERENT pull request head. Never trusted from the row alone: the
    candidate digest is recomputed independently and compared too."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_repair_custody(database, github)
    _record_repair_landing(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
    )
    _seed_merge_intent(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
        founding_candidate_sha=_sha("a-foreign-founding-candidate"),
        intent_suffix="foreign-candidate",
    )
    before = _whole_table_snapshots(database)
    before_counts = _counts(database)

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _whole_table_snapshots(database) == before
    assert _counts(database) == before_counts


def test_consume_landed_in_refuses_a_merge_intent_at_a_stale_revision(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A ``'landed'`` intent exists bound to THIS custody attempt's own
    founding review and the right head/merge sha -- but at a
    ``designation_revision``/``aggregate_revision`` the live row no
    longer carries. A stale revision is never treated as still-live
    authority."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_repair_custody(database, github)
    _record_repair_landing(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
    )
    _seed_merge_intent(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
        designation_revision=99999,
        intent_suffix="stale-revision",
    )
    before = _whole_table_snapshots(database)
    before_counts = _counts(database)

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _whole_table_snapshots(database) == before
    assert _counts(database) == before_counts


def test_consume_landed_in_refuses_while_the_merge_intent_is_still_merging(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """INFRA-375 correction 183f12dd (packet 1): the intent bound to
    THIS custody attempt, at the right head, is still ``'merging'`` --
    an external merge that may already have crossed the GitHub boundary
    before its receipt was recorded (a crash between
    ``AggregateMergeGate.consume`` and ``.record_receipt``). This is a
    typed, zero-write refusal exactly like any other unauthorized
    landing -- never a silent success -- and the supported recovery is
    the ORDINARY review-settlement reconciliation path
    (``ReviewService._reconcile_landed_founding_merge``), not a blind
    ``ci-repair-merged`` retry: once that path records the receipt, a
    fresh call finds a genuinely ``'landed'`` intent and succeeds."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_repair_custody(database, github)
    _record_repair_landing(
        database,
        merge_sha=corrective.merge_sha,
        combined_head_sha=corrective.candidate_sha,
    )
    _seed_merge_intent(
        database,
        merge_sha=None,
        combined_head_sha=corrective.candidate_sha,
        state="merging",
        intent_suffix="merging-no-receipt",
    )
    before = _whole_table_snapshots(database)
    before_counts = _counts(database)

    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert excinfo.value.code == CODE_CONSUME_AUTHORIZATION_MISMATCH
    assert _whole_table_snapshots(database) == before
    assert _counts(database) == before_counts


def test_consume_landed_in_refuses_a_stale_finalization_after_a_later_one(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A landing proven for an EARLIER finalization (head H1, merge M1)
    never authorizes consumption once the row has moved on to a LATER
    finalization at a different head H2 -- the stale (H1, M1) pair is
    never treated as still-live authority for the row's CURRENT
    finalized head. Simulates the row advancing through a second
    finalize cycle (revision and finalized_head_sha both move) while an
    earlier landing recorded against the FIRST cycle is left behind --
    exactly the shape a crash between an old landing and a corrected
    re-finalization would leave durable."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    stale_merge_sha = _sha("stale-cycle-one-merge")
    _finalize_and_land(database, github, merge_sha=stale_merge_sha)
    stale_row = _custody_row(database)
    assert stale_row is not None
    assert stale_row["finalized_head_sha"] == CORRECTIVE_HEAD
    assert stale_row["landed_merge_sha"] == stale_merge_sha

    # A later finalization cycle authorizes a NEW combined head, leaving
    # the stale landing's own (finalized_head, merge) pair no longer the
    # row's current authorization.
    later_head = _sha("cycle-two-combined-head")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET finalized_head_sha = ?, "
            "revision = revision + 1 WHERE project_key = ? AND "
            "pr_number = ? AND state = 'finalizing'",
            (later_head, PROJECT, CORRECTIVE_PR),
        )
    before = _custody_row(database)
    assert before is not None
    assert before["finalized_head_sha"] == later_head

    # A replay of the STALE (H1, M1) pair no longer matches the row's
    # CURRENT finalized head -- refused, zero writes.
    stale_corrective = _corrective_proven(
        candidate_sha=CORRECTIVE_HEAD, merge_sha=stale_merge_sha
    )
    with (
        database.transaction() as connection,
        pytest.raises(CiRepairCustodyRefused) as excinfo,
    ):
        service.consume_landed_in(connection, PROJECT, corrective=stale_corrective)
    assert excinfo.value.code == CODE_CONSUME_WRONG_HEAD
    assert _custody_row(database) == before


# --- (7) abandon ------------------------------------------------------------


def test_abandon_success(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())

    record = service.abandon(
        PROJECT,
        CORRECTIVE_PR,
        expected_custody_revision=1,
        expected_merger_thread_id=MERGER_THREAD_ID,
        expected_merger_generation=MERGER_GENERATION,
        reason="withdrawn by operator",
        by="operator",
    )
    assert record.state == "abandoned"
    assert record.custody_revision == 2

    events = database.execute(
        "SELECT event_type FROM events WHERE aggregate_type = "
        "'ci_repair_custody' ORDER BY sequence"
    ).fetchall()
    assert [row["event_type"] for row in events] == [
        "ci_repair_custody.bound",
        "ci_repair_custody.abandoned",
    ]
    # No longer live: a fresh ``begin`` for the same project succeeds.
    assert service.get(PROJECT) is None


# --- abandon/consume-then-rebind: the legitimate recovery path -------------


def test_begin_after_abandon_mints_a_new_custody_id_and_preserves_history(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """A mistaken bind, abandoned, then re-bound at the corrected head:
    the PRIMARY KEY change (project_key, pr_number, custody_id) means
    this is a fresh row, never an ``IntegrityError`` on the old one --
    and the abandoned row is retained, byte-identical, as history."""

    _ready(database, github)
    first = service.begin(**_begin_kwargs())
    service.abandon(
        PROJECT,
        CORRECTIVE_PR,
        expected_custody_revision=1,
        expected_merger_thread_id=MERGER_THREAD_ID,
        expected_merger_generation=MERGER_GENERATION,
        reason="mistaken bind",
        by="operator",
    )
    abandoned_snapshot = _custody_row_by_id(database, first.custody_id)
    assert abandoned_snapshot is not None
    assert abandoned_snapshot["state"] == "abandoned"

    # The corrected re-bind: a different corrective head, independently
    # reviewed, at the same pull request.
    corrected_head = _sha("corrected-corrective-head")
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(head_sha=corrected_head)
    _seed_corrective_review(
        database,
        review_id=f"review:{PROJECT}:evt-corrected",
        reviewed_sha=corrected_head,
        created_at="2026-09-16T02:00:00+00:00",
    )
    second = service.begin(**_begin_kwargs(expected_head=corrected_head))

    assert second.replayed is False
    assert second.custody_id != first.custody_id
    assert second.state == "accepting"
    assert second.head_sha == corrected_head

    # The abandoned row is untouched by the new bind.
    assert _custody_row_by_id(database, first.custody_id) == abandoned_snapshot

    # Exactly one LIVE row for the project (the partial unique index's
    # own guarantee, proven here through the service's own read).
    live = service.get(PROJECT)
    assert live is not None
    assert live.custody_id == second.custody_id
    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM ci_repair_custody WHERE "
                "project_key = ? AND state IN ('accepting', 'finalizing')",
                (PROJECT,),
            )
        )
        == 1
    )
    # Both rows survive as durable history for this pull request.
    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM ci_repair_custody WHERE "
                "project_key = ? AND pr_number = ?",
                (PROJECT, CORRECTIVE_PR),
            )
        )
        == 2
    )


def test_begin_after_consume_succeeds_when_no_other_live_custody_exists(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """After the corrective merge lands and ``consume_landed_in`` closes
    the custody, a FRESH ``begin`` for the SAME pull request (a second,
    independent repair round for the same corrective PR) succeeds with a
    new custody_id -- the consumed row is retained as history."""

    _ready(database, github)
    first = service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_and_land(database, github, merge_sha=corrective.merge_sha)
    with database.transaction() as connection:
        service.consume_landed_in(connection, PROJECT, corrective=corrective)

    consumed_snapshot = _custody_row_by_id(database, first.custody_id)
    assert consumed_snapshot is not None
    assert consumed_snapshot["state"] == "consumed"

    new_head = _sha("second-round-corrective-head")
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(head_sha=new_head)
    _seed_corrective_review(
        database,
        review_id=f"review:{PROJECT}:evt-second-round",
        reviewed_sha=new_head,
        created_at="2026-09-16T03:00:00+00:00",
    )
    second = service.begin(**_begin_kwargs(expected_head=new_head))

    assert second.replayed is False
    assert second.custody_id != first.custody_id
    assert second.state == "accepting"
    # The consumed row is untouched.
    assert _custody_row_by_id(database, first.custody_id) == consumed_snapshot


def test_begin_after_consume_refuses_while_another_live_custody_exists(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """Consuming one pull request's custody never authorizes rebinding a
    DIFFERENT pull request while ITS custody is still live -- the
    at-most-one-live-row-per-project rule still holds."""

    _ready(database, github)
    first = service.begin(**_begin_kwargs())
    corrective = _corrective_proven()
    _finalize_and_land(database, github, merge_sha=corrective.merge_sha)
    with database.transaction() as connection:
        service.consume_landed_in(connection, PROJECT, corrective=corrective)

    other_pr = 3617
    other_head = _sha("other-round-corrective-head")
    github.full_pulls[other_pr] = _corrective_pull(
        number=other_pr, head_sha=other_head, head_ref="feature/other-round"
    )
    _seed_corrective_review(
        database,
        review_id=f"review:{PROJECT}:evt-other-round",
        reviewed_sha=other_head,
        pr_number=other_pr,
        branch="feature/other-round",
    )
    service.begin(**_begin_kwargs(pr_number=other_pr, expected_head=other_head))

    # Now a THIRD attempt at the original pull request -- its own prior
    # custody is consumed (terminal), but a DIFFERENT live custody
    # exists for the project, so this refuses with zero writes.
    reattempt_head = _sha("reattempt-corrective-head")
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(head_sha=reattempt_head)
    _seed_corrective_review(
        database,
        review_id=f"review:{PROJECT}:evt-reattempt",
        reviewed_sha=reattempt_head,
        created_at="2026-09-16T04:00:00+00:00",
    )
    _assert_begin_refused(
        service,
        database,
        _begin_kwargs(expected_head=reattempt_head),
        CODE_CUSTODY_CONFLICT,
    )
    assert _custody_row_by_id(database, first.custody_id)["state"] == "consumed"


def test_record_returns_only_the_live_row(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    bound = service.begin(**_begin_kwargs())
    live = service.record(PROJECT, CORRECTIVE_PR)
    assert live is not None
    assert live.custody_id == bound.custody_id
    assert live.state == "accepting"

    service.abandon(
        PROJECT,
        CORRECTIVE_PR,
        expected_custody_revision=1,
        expected_merger_thread_id=MERGER_THREAD_ID,
        expected_merger_generation=MERGER_GENERATION,
        reason="mistaken bind",
        by="operator",
    )
    # The abandoned row is history, not "the" record for this PR anymore.
    assert service.record(PROJECT, CORRECTIVE_PR) is None


def test_history_lists_every_binding_attempt_oldest_first(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    assert service.history(PROJECT, CORRECTIVE_PR) == ()

    first = service.begin(**_begin_kwargs())
    service.abandon(
        PROJECT,
        CORRECTIVE_PR,
        expected_custody_revision=1,
        expected_merger_thread_id=MERGER_THREAD_ID,
        expected_merger_generation=MERGER_GENERATION,
        reason="mistaken bind",
        by="operator",
    )
    corrected_head = _sha("history-corrected-head")
    github.full_pulls[CORRECTIVE_PR] = _corrective_pull(head_sha=corrected_head)
    _seed_corrective_review(
        database,
        review_id=f"review:{PROJECT}:evt-history-corrected",
        reviewed_sha=corrected_head,
        created_at="2026-09-16T05:00:00+00:00",
    )
    second = service.begin(**_begin_kwargs(expected_head=corrected_head))

    history = service.history(PROJECT, CORRECTIVE_PR)
    assert [record.custody_id for record in history] == [
        first.custody_id,
        second.custody_id,
    ]
    assert history[0].state == "abandoned"
    assert history[1].state == "accepting"


def test_abandon_refuses_with_no_live_row(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    # A ready Merger channel is seeded so this refusal is isolated to
    # the no-live-row case, not a coincidental identity mismatch.
    _seed_reviewer_channel(database)
    before = _counts(database)
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="x",
            by="operator",
        )
    assert excinfo.value.code == CODE_NO_LIVE_CUSTODY
    assert _counts(database) == before


def test_abandon_refuses_stale_custody_revision(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    before = _custody_row(database)
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=2,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="x",
            by="operator",
        )
    assert excinfo.value.code == CODE_STALE_CUSTODY_REVISION
    assert _custody_row(database) == before


def test_abandon_refuses_on_a_wrong_merger_thread_id(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    before = _custody_row(database)
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id="thread-impostor",
            expected_merger_generation=MERGER_GENERATION,
            reason="x",
            by="operator",
        )
    assert excinfo.value.code == CODE_MERGER_IDENTITY_MISMATCH
    assert _custody_row(database) == before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


def test_abandon_refuses_on_a_stale_merger_generation(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    before = _custody_row(database)
    events_before = int(database.scalar("SELECT COUNT(*) FROM events"))
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION - 1,
            reason="x",
            by="operator",
        )
    assert excinfo.value.code == CODE_MERGER_IDENTITY_MISMATCH
    assert _custody_row(database) == before
    assert int(database.scalar("SELECT COUNT(*) FROM events")) == events_before


def test_abandon_refuses_while_a_member_is_stacked(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, "
            "position, incorporation_kind, state, "
            "stacked_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 0, "
            "'ancestor', 'stacked', ?, ?)",
            (
                PROJECT,
                CORRECTIVE_PR,
                _sha("corrective-member"),
                "ENG-99",
                f"review:{PROJECT}:evt-99",
                _sha("corrective-combined"),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    before = _custody_row(database)
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="x",
            by="operator",
        )
    assert excinfo.value.code == CODE_MEMBERS_STACKED
    assert _custody_row(database) == before


def test_abandon_refuses_with_a_live_publication_intent(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    _ready(database, github)
    service.begin(**_begin_kwargs())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET intent_state = 'pending' "
            "WHERE project_key = ? AND pr_number = ?",
            (PROJECT, CORRECTIVE_PR),
        )
    before = _custody_row(database)
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="x",
            by="operator",
        )
    assert excinfo.value.code == CODE_INTENT_PENDING
    assert _custody_row(database) == before


def test_abandon_after_the_row_was_consumed_refuses_with_no_live_custody(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """Flipping the row to ``consumed`` first (never CAS'd by this
    method's own UPDATE) means abandon's initial SELECT -- scoped to
    ``LIVE_STATES`` -- finds no live row at all, so this refuses with
    ``CODE_NO_LIVE_CUSTODY``, the same code a never-bound pull request
    gets; it does NOT exercise the CAS rowcount-conflict branch
    (``CODE_ABANDON_CONFLICT``), which ``Database.transaction()``'s
    ``BEGIN IMMEDIATE`` makes unreachable in practice (see the
    ``CODE_ABANDON_CONFLICT``/``CODE_CONSUME_CONFLICT`` comment in
    ``ci_repair_custody.py``)."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    with database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET state = 'consumed' "
            "WHERE project_key = ? AND pr_number = ?",
            (PROJECT, CORRECTIVE_PR),
        )
    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="x",
            by="operator",
        )
    assert excinfo.value.code == CODE_NO_LIVE_CUSTODY


# --- (7b) INFRA-375 packet 2: abandon is fenced against the exact --------
# --- aggregate merge-intent lifecycle -------------------------------------


def _abandon_fence_snapshot(database: Database) -> dict[str, Any]:
    def rows(table: str) -> list[tuple[Any, ...]]:
        return [
            tuple(row)
            for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
        ]

    return {
        "ci_repair_custody": rows("ci_repair_custody"),
        "aggregate_merge_intents": rows("aggregate_merge_intents"),
        "events": rows("events"),
    }


def _prove_repair_gate_intent(database: Database, github: FakeGithub) -> MergeIntent:
    """Finalize the live repair custody row and drive the REAL
    :class:`~hermes_orchestrator.merge.AggregateMergeGate` through
    ``prove`` for it -- exactly the shape
    ``tests/test_merge.py``'s own
    ``test_prepare_stack_finalize_and_gate_operate_only_on_the_live_repair_row``
    exercises for a repair row, minus the stack member (this custody's
    founding review alone authorizes finalize)."""

    _finalize_repair_custody(database, github)
    gate = AggregateMergeGate(
        database=database,
        obligations=lambda _pk: ("ci",),
        evidence=lambda: CiStatusEvidence(_AlwaysSuccessStatus()),
    )
    proven = gate.prove(
        PROJECT,
        repository=REPOSITORY,
        pr_number=CORRECTIVE_PR,
        branch=CORRECTIVE_BRANCH,
        combined_head_sha=CORRECTIVE_HEAD,
        founding_review_id=CORRECTIVE_REVIEW_ID,
        founding_candidate_sha=CORRECTIVE_HEAD,
    )
    assert isinstance(proven, MergeIntent)
    return proven


def test_abandon_refuses_while_the_gate_intent_is_observed(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """``AggregateMergeGate.prove`` has bound an ``'observed'`` intent
    for this custody's OWN pull request (this repair row IS the gate's
    target, exactly as ``tests/test_merge.py`` proves it can be) -- not
    yet re-proven or consumed at the GitHub boundary. ``abandon`` must
    not retire the custody underneath it."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    _prove_repair_gate_intent(database, github)
    before = _abandon_fence_snapshot(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="withdrawn by operator",
            by="operator",
        )
    assert excinfo.value.code == CODE_MERGE_INTENT_LIVE
    assert "observed" in str(excinfo.value)
    assert _abandon_fence_snapshot(database) == before


def test_abandon_refuses_while_the_gate_intent_is_merging(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """The intent has crossed to ``'merging'`` (``AggregateMergeGate.
    consume``) -- the GitHub merge call may already be issued, or its
    outcome unknown after a crash. ``abandon`` refuses exactly as it
    does for ``'observed'``: this is the "unknown external outcome"
    shape, and the supported recovery is retrying/reconciling the merge
    attempt itself, never abandoning custody out from under it."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    proven = _prove_repair_gate_intent(database, github)
    gate = AggregateMergeGate(
        database=database,
        obligations=lambda _pk: ("ci",),
        evidence=lambda: CiStatusEvidence(_AlwaysSuccessStatus()),
    )
    consumed = gate.consume(proven)
    assert isinstance(consumed, MergeIntent)
    assert consumed.state == "merging"
    before = _abandon_fence_snapshot(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="withdrawn by operator",
            by="operator",
        )
    assert excinfo.value.code == CODE_MERGE_INTENT_LIVE
    assert "merging" in str(excinfo.value)
    assert _abandon_fence_snapshot(database) == before


def test_abandon_refuses_while_the_gate_intent_has_landed_unreconciled(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """The GitHub merge already landed (``AggregateMergeGate.
    record_receipt``) but this custody row has not yet been reconciled
    by ``consume_landed_in`` -- ``abandon`` must not race that
    reconciliation: retiring the custody now would strand the landed
    merge with no live row left for ``ci-repair-merged`` to consume."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    proven = _prove_repair_gate_intent(database, github)
    gate = AggregateMergeGate(
        database=database,
        obligations=lambda _pk: ("ci",),
        evidence=lambda: CiStatusEvidence(_AlwaysSuccessStatus()),
    )
    consumed = gate.consume(proven)
    landed_merge_sha = _sha("landed-via-the-gate")
    assert gate.record_receipt(
        consumed, merge_sha=landed_merge_sha, relation="reviewed_tree_equivalent"
    )
    before = _abandon_fence_snapshot(database)

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=1,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="withdrawn by operator",
            by="operator",
        )
    assert excinfo.value.code == CODE_MERGE_INTENT_LIVE
    assert "landed" in str(excinfo.value)
    assert _abandon_fence_snapshot(database) == before


def test_abandon_succeeds_once_the_landed_intent_is_reconciled_by_consumption(
    database: Database, github: FakeGithub, service: CiRepairCustody
) -> None:
    """Every reachable merge-intent state has exactly one supported
    owner: once the landed intent is reconciled the ordinary way
    (``consume_landed_in``, exactly as ``ci-repair-merged`` calls it),
    the custody row is no longer LIVE at all, so a further ``abandon``
    refuses with the pre-existing ``CODE_NO_LIVE_CUSTODY`` -- never
    ``CODE_MERGE_INTENT_LIVE`` -- and no duplicate GitHub merge is ever
    possible because the row cannot be abandoned-then-rebound while the
    intent was live."""

    _ready(database, github)
    service.begin(**_begin_kwargs())
    proven = _prove_repair_gate_intent(database, github)
    gate = AggregateMergeGate(
        database=database,
        obligations=lambda _pk: ("ci",),
        evidence=lambda: CiStatusEvidence(_AlwaysSuccessStatus()),
    )
    consumed = gate.consume(proven)
    landed_merge_sha = _sha("landed-then-reconciled")
    gate.record_receipt(
        consumed, merge_sha=landed_merge_sha, relation="reviewed_tree_equivalent"
    )
    # The founder's own review settlement records the proven landing on
    # the custody row itself (``ReviewService._record_repair_landing``)
    # -- the gate's own receipt (above) never touches ``ci_repair_
    # custody`` -- so ``consume_landed_in`` has its required
    # authorization to reconcile against.
    _record_repair_landing(
        database, merge_sha=landed_merge_sha, combined_head_sha=CORRECTIVE_HEAD
    )
    corrective = _corrective_proven(merge_sha=landed_merge_sha)
    with database.transaction() as connection:
        record = service.consume_landed_in(connection, PROJECT, corrective=corrective)
    assert record.state == "consumed"

    with pytest.raises(CiRepairCustodyRefused) as excinfo:
        service.abandon(
            PROJECT,
            CORRECTIVE_PR,
            expected_custody_revision=record.custody_revision,
            expected_merger_thread_id=MERGER_THREAD_ID,
            expected_merger_generation=MERGER_GENERATION,
            reason="withdrawn by operator",
            by="operator",
        )
    assert excinfo.value.code == CODE_NO_LIVE_CUSTODY


def test_begin_two_connections_identical_call_at_once_yields_one_row(
    tmp_path: Path,
) -> None:
    """Two threads, each on its OWN :class:`Database` connection against
    the same file, call ``begin`` with IDENTICAL valid inputs at the
    same instant. ``Database.transaction()`` opens ``BEGIN IMMEDIATE``
    (db.py ~522-531), so SQLite serializes the two writers: whichever
    acquires the write lock second does not race the CAS -- it opens
    its OWN transaction only after the first commits, and its "does a
    live row already exist" read then sees the winner's already-durable
    row, and every one of its bound identities matches this call's own
    inputs exactly, so it returns that row as an identical REPLAY
    (``replayed=True``) rather than refusing -- the correct outcome,
    since nothing about this second call's authority or identity is
    wrong, only its timing lost the race to mint a fresh id."""

    import threading

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    github = FakeGithub()
    _ready(seed, github)
    seed.close()

    barrier = threading.Barrier(2)
    results: dict[str, Any] = {}
    errors: dict[str, CiRepairCustodyRefused] = {}

    def attempt(name: str) -> None:
        database = Database.open(db_path)
        try:
            window = CiWindow(
                database=database, status=FakeStatusPort(), now=lambda: NOW
            )
            worker_service = CiRepairCustody(
                projects=PROJECTS,
                github=github,
                database=database,
                window=window,
                now=lambda: NOW,
            )
            barrier.wait()
            try:
                results[name] = worker_service.begin(**_begin_kwargs())
            except CiRepairCustodyRefused as error:
                errors[name] = error
        finally:
            database.close()

    threads = [
        threading.Thread(target=attempt, args=(f"worker-{index}",))
        for index in range(2)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors, {name: error.code for name, error in errors.items()}
    assert len(results) == 2
    assert sorted(record.replayed for record in results.values()) == [False, True]
    fresh = next(record for record in results.values() if not record.replayed)
    replayed = next(record for record in results.values() if record.replayed)
    assert fresh.custody_id == replayed.custody_id

    live = Database.open(db_path)
    try:
        rows = live.execute(
            "SELECT * FROM ci_repair_custody WHERE project_key = ?", (PROJECT,)
        ).fetchall()
        assert len(rows) == 1
        events = live.execute(
            "SELECT event_type FROM events WHERE aggregate_type = "
            "'ci_repair_custody'"
        ).fetchall()
        assert [row["event_type"] for row in events] == ["ci_repair_custody.bound"]
    finally:
        live.close()
