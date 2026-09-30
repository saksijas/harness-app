"""Verify the optimistic CircleCI merge window at the intake boundary."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_window import (
    CiCheck,
    CircleCiIntakeGate,
    CiWindow,
    LineageResolution,
    MergeWindowExhausted,
    PriorMergeFailed,
    ReconciliationIdentity,
    ReconciliationIdentityMismatch,
    ReconciliationPending,
    StoppedFailureRefused,
    UnresolvedMerge,
    _normalize_authorities,
    _packet_to_dict,
)
from hermes_orchestrator.circleci import (
    CircleCiClient,
    CircleCiError,
    CircleCiHistoryExhausted,
    CircleCiResponse,
    CircleCiStatusAdapter,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    GitHubActionsClient,
    GitHubActionsStatusAdapter,
    GitHubError,
    GitHubResponse,
)
from hermes_orchestrator.manifests import MANIFEST_VERSION, CandidateManifest
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.review_intake import (
    CandidateRejected,
    CompositeIntakeGate,
)
from hermes_orchestrator.verdicts import CorrectionPacket

REPOSITORY = "j-paterson/demo"
SLUG = "gh/j-paterson/demo"
CANDIDATE = "1" * 40
MERGE_A = "a1" * 20
MERGE_B = "b2" * 20
MERGE_C = "c3" * 20
NOW = datetime(2026, 8, 28, tzinfo=UTC)
IDENTITY = ReconciliationIdentity(
    status="FABLE_READY",
    candidate_sha="2" * 40,
    base_sha="4" * 40,
    branch="feature/eng-10",
    issues=("ENG-10",),
)


@dataclass
class Clock:
    """Deterministic advancing clock for lease expiry tests."""

    value: datetime

    def now(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value = self.value + timedelta(seconds=seconds)


def proven(
    merge_sha: str = MERGE_A,
    pr_number: int = 14,
    candidate_sha: str = CANDIDATE,
    candidate_branch: str = "feature/eng-9",
) -> ProvenMerge:
    return ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=pr_number,
        candidate_sha=candidate_sha,
        candidate_branch=candidate_branch,
        merge_sha=merge_sha,
        integration_branch="main",
        relation="reviewed_tree_equivalent",
    )


def candidate_manifest() -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-2",
        status="FABLE_READY",
        candidate_sha="2" * 40,
        base_sha="4" * 40,
        branch="feature/eng-10",
        linear_issues=("ENG-10",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at="2026-08-28T00:00:00+00:00",
    )


@dataclass
class FakeStatusPort:
    """Recording CI status port with programmable per-SHA outcomes.

    ``start_page_tokens`` records the INFRA-333 P4 continuation kwarg
    ``CiWindow`` forwards for the circleci provider, kept separate from
    ``calls`` so every existing ``calls == [...]`` assertion (written
    before the continuation existed) stays a plain 3-tuple.
    """

    results: dict[str, CiCheck | Exception] = field(default_factory=dict)
    calls: list[tuple[str, str, str]] = field(default_factory=list)
    start_page_tokens: list[str | None] = field(default_factory=list)

    def check(
        self,
        project_slug: str,
        branch: str,
        merge_sha: str,
        *,
        start_page_token: str | None = None,
    ) -> CiCheck:
        self.calls.append((project_slug, branch, merge_sha))
        self.start_page_tokens.append(start_page_token)
        result = self.results[merge_sha]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def port() -> FakeStatusPort:
    return FakeStatusPort()


@pytest.fixture
def window(database: Database, port: FakeStatusPort) -> CiWindow:
    return CiWindow(
        database=database,
        status=port,
        max_unresolved=2,
        now=lambda: NOW,
    )


def success() -> CiCheck:
    return CiCheck(outcome="success", reason="all workflows succeeded")


def running() -> CiCheck:
    return CiCheck(outcome="nonterminal", reason="workflow build-test running")


def failed() -> CiCheck:
    return CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=("pipeline 42 workflow build-test failed", "job pytest failed"),
    )


def test_record_merge_is_durable_idempotent_and_queries_nothing(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven())
    window.record_merge(proven())
    restarted = CiWindow(
        database=database, status=port, max_unresolved=2, now=lambda: NOW
    )
    assert [i.merge_sha for i in restarted.unresolved_items("demo")] == [MERGE_A]
    assert port.calls == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"pr_number": 15},
        {"candidate_sha": "9" * 40},
        {"candidate_branch": "feature/other"},
    ],
)
def test_record_merge_rejects_conflicting_identity(
    window: CiWindow, overrides: dict[str, Any]
) -> None:
    window.record_merge(proven())
    with pytest.raises(ValueError, match="identity"):
        window.record_merge(proven(**overrides))


def test_reconcile_with_no_unresolved_is_clear_and_silent(
    window: CiWindow, port: FakeStatusPort
) -> None:
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert port.calls == []


def test_successful_prior_merge_resolves_durably_once(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = success()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A,)
    assert port.calls == [(SLUG, "main", MERGE_A)]
    restarted = CiWindow(
        database=database, status=port, max_unresolved=2, now=lambda: NOW
    )
    second = restarted.reconcile_at_intake("demo")
    assert second.kind == "clear"
    assert port.calls == [(SLUG, "main", MERGE_A)]


def test_failed_prior_merge_blocks_with_actionable_packet(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = failed()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    packet = decision.packet
    assert packet is not None
    assert packet.severity == "Critical"
    assert packet.repository == REPOSITORY
    assert packet.pr_number == 14
    assert packet.reviewed_sha == CANDIDATE
    assert packet.branch == "feature/eng-9"
    assert MERGE_A in packet.evidence
    assert "build-test" in packet.evidence
    assert packet.required_tests


def test_failure_is_durable_and_blocks_without_requerying_ci(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = failed()
    window.reconcile_at_intake("demo")
    assert len(port.calls) == 1
    restarted = CiWindow(
        database=database, status=port, max_unresolved=2, now=lambda: NOW
    )
    decision = restarted.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    assert decision.packet is not None
    assert decision.packet.reviewed_sha == CANDIDATE
    assert decision.packet.branch == "feature/eng-9"
    assert len(port.calls) == 1


def test_mark_corrected_unblocks_after_the_lead_fixes_the_failure(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    window.mark_corrected("demo", MERGE_A)
    assert window.reconcile_at_intake("demo").kind == "clear"


def test_mark_corrected_requires_a_failed_item(window: CiWindow) -> None:
    window.record_merge(proven())
    with pytest.raises(ValueError, match="failed"):
        window.mark_corrected("demo", MERGE_A)


def test_later_successful_integration_merge_clears_prior_failure(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """A later green integration head includes and supersedes the failed one."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    window.record_merge(
        proven(
            MERGE_B,
            pr_number=15,
            candidate_sha="5" * 40,
            candidate_branch="feature/eng-10",
        )
    )
    port.results[MERGE_B] = success()

    decision = window.reconcile_at_intake("demo")

    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_B,)
    assert port.calls == [(SLUG, "main", MERGE_A), (SLUG, "main", MERGE_B)]
    rows = database.execute(
        "SELECT merge_sha, state, reason FROM ci_merge_ledger "
        "ORDER BY recorded_at, rowid"
    ).fetchall()
    assert [(row["merge_sha"], row["state"]) for row in rows] == [
        (MERGE_A, "corrected"),
        (MERGE_B, "resolved"),
    ]
    assert MERGE_B in str(rows[0]["reason"])


def test_later_running_integration_head_replaces_prior_failure(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """Only the newest head on an integration branch consumes capacity."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    window.record_merge(
        proven(
            MERGE_B,
            pr_number=15,
            candidate_sha="5" * 40,
            candidate_branch="feature/eng-10",
        )
    )
    port.results[MERGE_B] = running()

    decision = window.reconcile_at_intake("demo")

    assert decision.kind == "clear"
    assert decision.unresolved == (MERGE_B,)
    rows = database.execute(
        "SELECT merge_sha, state FROM ci_merge_ledger "
        "ORDER BY recorded_at, rowid"
    ).fetchall()
    assert [(row["merge_sha"], row["state"]) for row in rows] == [
        (MERGE_A, "corrected"),
        (MERGE_B, "unresolved"),
    ]


def test_two_nonterminal_merges_defer_a_third_with_bounded_queries(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    window.record_merge(proven(MERGE_B, pr_number=15))
    port.results[MERGE_A] = running()
    port.results[MERGE_B] = running()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "deferred_window_full"
    assert set(decision.unresolved) == {MERGE_A, MERGE_B}
    assert len(port.calls) == 2


def test_one_resolution_reopens_the_window(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    window.record_merge(proven(MERGE_B, pr_number=15))
    port.results[MERGE_A] = success()
    port.results[MERGE_B] = running()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A,)
    assert decision.unresolved == (MERGE_B,)


def test_ambiguous_circleci_never_fabricates_success(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = CircleCiError("connection refused")
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == ()
    assert decision.unresolved == (MERGE_A,)
    assert [i.merge_sha for i in window.unresolved_items("demo")] == [MERGE_A]


def test_ambiguous_circleci_with_full_window_defers(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    window.record_merge(proven(MERGE_B, pr_number=15))
    port.results[MERGE_A] = CircleCiError("connection refused")
    port.results[MERGE_B] = CircleCiError("connection refused")
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "deferred_window_full"


def test_prior_failure_stops_before_checking_later_items(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    window.record_merge(proven(MERGE_B, pr_number=15))
    port.results[MERGE_A] = failed()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    assert len(port.calls) == 1


def test_window_requires_positive_capacity(
    database: Database, port: FakeStatusPort
) -> None:
    with pytest.raises(ValueError, match="max_unresolved"):
        CiWindow(database=database, status=port, max_unresolved=0, now=lambda: NOW)


def test_projects_are_isolated(window: CiWindow, port: FakeStatusPort) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = running()
    other = window.reconcile_at_intake("other-project")
    assert other.kind == "clear"
    assert port.calls == []


def test_gate_blocks_new_candidate_on_prior_failure(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(candidate_branch="feature/eng-10"))
    port.results[MERGE_A] = failed()
    gate = CircleCiIntakeGate(window)
    with pytest.raises(PriorMergeFailed) as excinfo:
        gate.validate("demo", candidate_manifest())
    assert isinstance(excinfo.value, CandidateRejected)
    assert excinfo.value.packet.reviewed_sha == CANDIDATE


def test_gate_defers_new_candidate_when_window_is_full(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    window.record_merge(proven(MERGE_B, pr_number=15))
    port.results[MERGE_A] = running()
    port.results[MERGE_B] = running()
    gate = CircleCiIntakeGate(window)
    with pytest.raises(MergeWindowExhausted) as excinfo:
        gate.validate("demo", candidate_manifest())
    assert isinstance(excinfo.value, CandidateRejected)
    assert set(excinfo.value.unresolved) == {MERGE_A, MERGE_B}


def test_gate_admits_when_window_permits(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = success()
    CircleCiIntakeGate(window).validate("demo", candidate_manifest())


def test_composite_gate_runs_ci_reconciliation_before_github(
    window: CiWindow, port: FakeStatusPort
) -> None:
    order: list[str] = []

    class RecordingGithubGate:
        def validate(self, project_key: str, candidate: Any) -> None:
            order.append("github")

    class RecordingCiGate(CircleCiIntakeGate):
        def validate(self, project_key: str, candidate: Any) -> None:
            order.append("ci")
            super().validate(project_key, candidate)

    composite = CompositeIntakeGate((RecordingCiGate(window), RecordingGithubGate()))
    composite.validate("demo", candidate_manifest())
    assert order == ["ci", "github"]


def test_composite_gate_stops_at_first_failure(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(candidate_branch="feature/eng-10"))
    port.results[MERGE_A] = failed()

    class MustNotRun:
        def validate(self, project_key: str, candidate: Any) -> None:
            raise AssertionError("the GitHub gate must not run after CI blocks")

    composite = CompositeIntakeGate((CircleCiIntakeGate(window), MustNotRun()))
    with pytest.raises(PriorMergeFailed):
        composite.validate("demo", candidate_manifest())


def test_composite_gate_requires_at_least_one_gate() -> None:
    with pytest.raises(ValueError, match="gate"):
        CompositeIntakeGate(())


def test_duplicate_event_replays_the_decision_with_zero_ci_calls(
    window: CiWindow, port: FakeStatusPort
) -> None:
    """Only one eligible event boundary may reconcile; replays are silent."""

    window.record_merge(proven())
    port.results[MERGE_A] = running()
    first = window.reconcile_event("demo", "evt-9", IDENTITY)
    assert first.kind == "clear"
    assert len(port.calls) == 1
    second = window.reconcile_event("demo", "evt-9", IDENTITY)
    assert second.kind == "clear"
    assert second.unresolved == first.unresolved
    assert len(port.calls) == 1


def test_duplicate_failure_event_replays_the_packet_without_ci(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(candidate_branch="feature/eng-10"))
    port.results[MERGE_A] = failed()
    gate = CircleCiIntakeGate(window)
    with pytest.raises(PriorMergeFailed):
        gate.validate("demo", candidate_manifest())
    calls = len(port.calls)
    with pytest.raises(PriorMergeFailed) as excinfo:
        gate.validate("demo", candidate_manifest())
    assert len(port.calls) == calls
    assert excinfo.value.packet.reviewed_sha == CANDIDATE


def test_live_lease_claim_fails_closed_without_ci(
    database: Database, window: CiWindow, port: FakeStatusPort
) -> None:
    """A live claim held by another owner never yields a second query."""

    window.record_merge(proven())
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_reconciliation_claims("
            "project_key, event_id, identity_json, state, owner_token, "
            "lease_expires_at, decision_json, created_at, updated_at"
            ") VALUES ('demo', 'evt-9', ?, 'claimed', ?, ?, "
            "NULL, ?, ?)",
            (
                IDENTITY.as_json(),
                "f" * 32,
                (NOW + timedelta(seconds=300)).isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    with pytest.raises(ReconciliationPending):
        window.reconcile_event("demo", "evt-9", IDENTITY)
    assert port.calls == []


def test_concurrent_same_event_yields_one_authoritative_reconciliation(
    tmp_path: Path,
) -> None:
    import threading

    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    port = FakeStatusPort()
    port.results[MERGE_A] = running()
    CiWindow(
        database=seed, status=port, max_unresolved=2, now=lambda: NOW
    ).record_merge(proven())
    seed.close()

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def attempt(name: str) -> None:
        database = Database.open(db_path)
        window = CiWindow(
            database=database, status=port, max_unresolved=2, now=lambda: NOW
        )
        barrier.wait()
        try:
            decision = window.reconcile_event("demo", "evt-race", IDENTITY)
            results[name] = decision.kind
        except ReconciliationPending:
            results[name] = "pending"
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

    assert len(port.calls) == 1
    decided = [kind for kind in results.values() if kind != "pending"]
    assert decided
    assert set(decided) == {"clear"}


def test_no_intake_admits_past_a_durable_failure_across_connections(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    port = FakeStatusPort()
    port.results[MERGE_A] = failed()
    first_db = Database.open(db_path)
    first = CiWindow(database=first_db, status=port, max_unresolved=2, now=lambda: NOW)
    first.record_merge(proven())
    decision_one = first.reconcile_event("demo", "evt-1", IDENTITY)
    assert decision_one.kind == "blocked_prior_failure"
    first_db.close()
    calls = len(port.calls)

    port.results[MERGE_A] = success()
    second_db = Database.open(db_path)
    second = CiWindow(
        database=second_db, status=port, max_unresolved=2, now=lambda: NOW
    )
    decision = second.reconcile_event("demo", "evt-2", IDENTITY)
    second_db.close()
    assert decision.kind == "blocked_prior_failure"
    assert decision.packet is not None
    assert len(port.calls) == calls


def test_decision_derives_from_committed_state_not_local_observation(
    database: Database,
) -> None:
    """A success observation loses to a durably committed competing failure."""

    import json as jsonlib
    import sqlite3

    packet_json = jsonlib.dumps(
        {
            "severity": "Critical",
            "repository": REPOSITORY,
            "branch": "feature/eng-9",
            "pr_number": 14,
            "reviewed_sha": CANDIDATE,
            "evidence": f"merge {MERGE_A}: workflow build-test failed",
            "acceptance_criterion": "CI must succeed",
            "required_correction": "fix CI",
            "required_tests": ["CircleCI: rerun"],
        },
        sort_keys=True,
        separators=(",", ":"),
    )

    class CompetingPort:
        def __init__(self, path: Path) -> None:
            self.path = path
            self.calls = 0

        def check(
            self,
            project_slug: str,
            branch: str,
            merge_sha: str,
            *,
            start_page_token: str | None = None,
        ) -> CiCheck:
            self.calls += 1
            competing = sqlite3.connect(self.path)
            competing.execute(
                "UPDATE ci_merge_ledger SET state = 'failed', "
                "packet_json = ? WHERE project_key = 'demo' "
                "AND merge_sha = ?",
                (packet_json, merge_sha),
            )
            competing.commit()
            competing.close()
            return success()

    port = CompetingPort(database.path)
    window = CiWindow(database=database, status=port, max_unresolved=2, now=lambda: NOW)
    window.record_merge(proven())
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    assert decision.packet is not None
    assert decision.packet.reviewed_sha == CANDIDATE
    assert port.calls == 1


def test_packet_fields_are_sanitized_and_bounded(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = CiCheck(
        outcome="failure",
        reason="workflow evil\r\n\x1b[31m" + "z" * 400,
        evidence=(
            "line one\nline two\x00" + "q" * 400,
            "Circle-Token: leaked-secret\r\n",
        ),
    )
    decision = window.reconcile_at_intake("demo")
    packet = decision.packet
    assert packet is not None
    for text in (
        packet.evidence,
        packet.required_correction,
        *packet.required_tests,
    ):
        assert "\n" not in text and "\r" not in text
        assert "\x1b" not in text and "\x00" not in text
        assert len(text) <= 700
        assert "leaked-secret" not in text


def test_replay_never_overrides_more_restrictive_durable_state(
    window: CiWindow, port: FakeStatusPort
) -> None:
    """The exact reviewed regression: stale clear must yield to failure."""

    window.record_merge(proven())
    port.results[MERGE_A] = running()
    first = window.reconcile_event("demo", "evt-a", IDENTITY)
    assert first.kind == "clear"
    port.results[MERGE_A] = failed()
    second = window.reconcile_event("demo", "evt-b", IDENTITY)
    assert second.kind == "blocked_prior_failure"
    calls = len(port.calls)
    replay = window.reconcile_event("demo", "evt-a", IDENTITY)
    assert replay.kind == "blocked_prior_failure"
    assert replay.packet is not None
    assert replay.packet.reviewed_sha == CANDIDATE
    assert len(port.calls) == calls


def test_success_then_later_failure_blocks_the_stale_replay(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = success()
    first = window.reconcile_event("demo", "evt-a", IDENTITY)
    assert first.kind == "clear"
    assert first.resolved == (MERGE_A,)
    window.record_merge(proven(MERGE_B, pr_number=15))
    port.results[MERGE_B] = failed()
    assert (
        window.reconcile_event("demo", "evt-b", IDENTITY).kind
        == "blocked_prior_failure"
    )
    calls = len(port.calls)
    replay = window.reconcile_event("demo", "evt-a", IDENTITY)
    assert replay.kind == "blocked_prior_failure"
    assert len(port.calls) == calls


def test_replayed_clear_becomes_deferred_when_window_filled(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = running()
    first = window.reconcile_event("demo", "evt-a", IDENTITY)
    assert first.kind == "clear"
    window.record_merge(proven(MERGE_B, pr_number=15))
    calls = len(port.calls)
    replay = window.reconcile_event("demo", "evt-a", IDENTITY)
    assert replay.kind == "deferred_window_full"
    assert set(replay.unresolved) == {MERGE_A, MERGE_B}
    assert len(port.calls) == calls


def test_gate_never_reports_clear_when_durable_state_defers(
    window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = running()
    gate = CircleCiIntakeGate(window)
    gate.validate("demo", candidate_manifest())
    window.record_merge(proven(MERGE_B, pr_number=15))
    calls = len(port.calls)
    with pytest.raises(MergeWindowExhausted):
        gate.validate("demo", candidate_manifest())
    assert len(port.calls) == calls


def test_expired_lease_allows_exactly_one_recovery_reconciliation(
    tmp_path: Path,
) -> None:
    """Post-crash recovery re-reads read-only CI state once; never polls."""

    clock = Clock(NOW)
    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    port = FakeStatusPort()
    port.results[MERGE_A] = running()
    window = CiWindow(database=database, status=port, max_unresolved=2, now=clock.now)
    window.record_merge(proven())
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_reconciliation_claims("
            "project_key, event_id, identity_json, state, owner_token, "
            "lease_expires_at, decision_json, created_at, updated_at"
            ") VALUES ('demo', 'evt-9', ?, 'claimed', ?, ?, "
            "NULL, ?, ?)",
            (
                IDENTITY.as_json(),
                "e" * 32,
                (NOW + timedelta(seconds=300)).isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    with pytest.raises(ReconciliationPending):
        window.reconcile_event("demo", "evt-9", IDENTITY)
    assert port.calls == []
    clock.advance(301)
    restarted = CiWindow(
        database=database, status=port, max_unresolved=2, now=clock.now
    )
    decision = restarted.reconcile_event("demo", "evt-9", IDENTITY)
    assert decision.kind == "clear"
    assert len(port.calls) == 1
    replay = restarted.reconcile_event("demo", "evt-9", IDENTITY)
    assert replay.kind == "clear"
    assert len(port.calls) == 1
    database.close()


def test_two_connection_expired_lease_recovery_has_one_winner(
    tmp_path: Path,
) -> None:
    import threading

    clock = Clock(NOW)
    db_path = tmp_path / "state.db"
    seed = Database.open(db_path)
    port = FakeStatusPort()
    port.results[MERGE_A] = running()
    CiWindow(database=seed, status=port, max_unresolved=2, now=clock.now).record_merge(
        proven()
    )
    with seed.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_reconciliation_claims("
            "project_key, event_id, identity_json, state, owner_token, "
            "lease_expires_at, decision_json, created_at, updated_at"
            ") VALUES ('demo', 'evt-9', ?, 'claimed', ?, ?, "
            "NULL, ?, ?)",
            (
                IDENTITY.as_json(),
                "e" * 32,
                NOW.isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    seed.close()
    clock.advance(1)

    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def attempt(name: str) -> None:
        database = Database.open(db_path)
        recovering = CiWindow(
            database=database, status=port, max_unresolved=2, now=clock.now
        )
        barrier.wait()
        try:
            results[name] = recovering.reconcile_event("demo", "evt-9", IDENTITY).kind
        except ReconciliationPending:
            results[name] = "pending"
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

    assert len(port.calls) == 1
    decided = [kind for kind in results.values() if kind != "pending"]
    assert decided
    assert set(decided) == {"clear"}


def test_event_reuse_with_different_identity_fails_closed(
    window: CiWindow, port: FakeStatusPort
) -> None:
    """An event id may never replay under a different wake identity."""

    window.record_merge(proven())
    port.results[MERGE_A] = running()
    window.reconcile_event("demo", "evt-9", IDENTITY)
    calls = len(port.calls)
    foreign = ReconciliationIdentity(
        status="FABLE_READY",
        candidate_sha="9" * 40,
        base_sha="4" * 40,
        branch="feature/eng-10",
        issues=("ENG-10",),
    )
    with pytest.raises(ReconciliationIdentityMismatch):
        window.reconcile_event("demo", "evt-9", foreign)
    assert len(port.calls) == calls


def test_identity_mismatch_beats_pending_on_a_live_claim(
    database: Database, window: CiWindow, port: FakeStatusPort
) -> None:
    window.record_merge(proven())
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_reconciliation_claims("
            "project_key, event_id, identity_json, state, owner_token, "
            "lease_expires_at, decision_json, created_at, updated_at"
            ") VALUES ('demo', 'evt-9', ?, 'claimed', ?, ?, "
            "NULL, ?, ?)",
            (
                IDENTITY.as_json(),
                "f" * 32,
                (NOW + timedelta(seconds=300)).isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    foreign = ReconciliationIdentity(
        status="FABLE_REWORK_READY",
        candidate_sha="2" * 40,
        base_sha="4" * 40,
        branch="feature/eng-10",
        issues=("ENG-10",),
    )
    with pytest.raises(ReconciliationIdentityMismatch):
        window.reconcile_event("demo", "evt-9", foreign)
    assert port.calls == []


@dataclass
class InterleavingPort:
    """Port whose check suspends the caller while another owner acts."""

    result: CiCheck
    before_return: Any
    calls: int = 0

    def check(
        self,
        project_slug: str,
        branch: str,
        merge_sha: str,
        *,
        start_page_token: str | None = None,
    ) -> CiCheck:
        self.calls += 1
        self.before_return()
        return self.result


def test_stale_owner_success_cannot_resolve_after_recovery(
    tmp_path: Path,
) -> None:
    """Reviewed reproduction: stale success must not mask current failure."""

    clock = Clock(NOW)
    db_path = tmp_path / "state.db"
    db_stale = Database.open(db_path)
    db_current = Database.open(db_path)
    port_current = FakeStatusPort()
    port_current.results[MERGE_A] = failed()
    window_current = CiWindow(
        database=db_current,
        status=port_current,
        max_unresolved=2,
        now=clock.now,
    )
    outcome: dict[str, Any] = {}

    def while_stale_is_suspended() -> None:
        clock.advance(301)
        outcome["current"] = window_current.reconcile_event("demo", "evt-9", IDENTITY)

    port_stale = InterleavingPort(success(), while_stale_is_suspended)
    window_stale = CiWindow(
        database=db_stale, status=port_stale, max_unresolved=2, now=clock.now
    )
    window_stale.record_merge(proven())
    decision_stale = window_stale.reconcile_event("demo", "evt-9", IDENTITY)

    assert outcome["current"].kind == "blocked_prior_failure"
    assert port_current.calls == [(SLUG, "main", MERGE_A)]
    assert decision_stale.kind == "blocked_prior_failure"
    row = db_stale.execute(
        "SELECT state FROM ci_merge_ledger "
        "WHERE project_key = 'demo' AND merge_sha = ?",
        (MERGE_A,),
    ).fetchone()
    assert row["state"] == "failed"
    db_stale.close()
    db_current.close()


def test_stale_owner_failure_cannot_persist_after_current_success(
    tmp_path: Path,
) -> None:
    """Inverse ordering: a stale failure must not override current success."""

    clock = Clock(NOW)
    db_path = tmp_path / "state.db"
    db_stale = Database.open(db_path)
    db_current = Database.open(db_path)
    port_current = FakeStatusPort()
    port_current.results[MERGE_A] = success()
    window_current = CiWindow(
        database=db_current,
        status=port_current,
        max_unresolved=2,
        now=clock.now,
    )
    outcome: dict[str, Any] = {}

    def while_stale_is_suspended() -> None:
        clock.advance(301)
        outcome["current"] = window_current.reconcile_event("demo", "evt-9", IDENTITY)

    port_stale = InterleavingPort(failed(), while_stale_is_suspended)
    window_stale = CiWindow(
        database=db_stale, status=port_stale, max_unresolved=2, now=clock.now
    )
    window_stale.record_merge(proven())
    decision_stale = window_stale.reconcile_event("demo", "evt-9", IDENTITY)

    assert outcome["current"].kind == "clear"
    assert outcome["current"].resolved == (MERGE_A,)
    assert decision_stale.kind == "clear"
    row = db_stale.execute(
        "SELECT state FROM ci_merge_ledger "
        "WHERE project_key = 'demo' AND merge_sha = ?",
        (MERGE_A,),
    ).fetchone()
    assert row["state"] == "resolved"
    db_stale.close()
    db_current.close()


@pytest.mark.parametrize(
    "column,value",
    [
        ("lease_expires_at", ""),
        ("lease_expires_at", "not-a-timestamp"),
        ("lease_expires_at", "2026-08-28T00:00:00"),
        ("lease_expires_at", "2026-13-99T99:99:99+00:00"),
        ("owner_token", ""),
        ("owner_token", "not-a-generated-token"),
        ("owner_token", "a" * 31),
        ("owner_token", "a" * 33),
        ("owner_token", "A" * 32),
        ("owner_token", "g" * 32),
        ("owner_token", "a" * 31 + " "),
        ("state", "weird"),
        ("identity_json", ""),
    ],
)
def test_malformed_claim_state_fails_closed_before_any_ci_call(
    database: Database,
    window: CiWindow,
    port: FakeStatusPort,
    column: str,
    value: str,
) -> None:
    from hermes_orchestrator.ci_window import ReconciliationClaimCorrupt

    window.record_merge(proven())
    port.results[MERGE_A] = running()
    values = {
        "identity_json": IDENTITY.as_json(),
        "state": "claimed",
        "owner_token": "ffffffffffffffffffffffffffffffff",
        "lease_expires_at": (NOW + timedelta(seconds=300)).isoformat(),
    }
    values[column] = value
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_reconciliation_claims("
            "project_key, event_id, identity_json, state, owner_token, "
            "lease_expires_at, decision_json, created_at, updated_at"
            ") VALUES ('demo', 'evt-9', ?, ?, ?, ?, NULL, ?, ?)",
            (
                values["identity_json"],
                values["state"],
                values["owner_token"],
                values["lease_expires_at"],
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    with pytest.raises(ReconciliationClaimCorrupt):
        window.reconcile_event("demo", "evt-9", IDENTITY)
    assert port.calls == []
    row = database.execute(
        "SELECT identity_json, state, owner_token, lease_expires_at "
        "FROM ci_reconciliation_claims "
        "WHERE project_key = 'demo' AND event_id = 'evt-9'"
    ).fetchone()
    assert {
        "identity_json": row["identity_json"],
        "state": row["state"],
        "owner_token": row["owner_token"],
        "lease_expires_at": row["lease_expires_at"],
    } == values


def test_credential_shaped_evidence_is_redacted_in_the_packet(
    window: CiWindow, port: FakeStatusPort
) -> None:
    """Controlled remote names must never persist secrets verbatim."""

    window.record_merge(proven())
    port.results[MERGE_A] = CiCheck(
        outcome="failure",
        reason="workflow Circle-Token: controlled-secret failed",
        evidence=(
            "job deploy Authorization: Bearer controlled.jwt failed",
            "auth Authorization: Basic dXNlcjpwYXNz was sent",
            'auth Authorization: Digest username="Mufasa", realm="test", '
            'nonce="abc123nonce", response="deadbeef"',
            "auth Authorization=CustomScheme part-one part-two part-three",
            "api_key=controlled-key was rejected",
            "password: controlled-pass expired",
        ),
    )
    decision = window.reconcile_at_intake("demo")
    packet = decision.packet
    assert packet is not None
    persisted = " ".join(
        (
            packet.evidence,
            packet.required_correction,
            *packet.required_tests,
        )
    )
    assert "controlled-secret" not in persisted
    assert "controlled.jwt" not in persisted
    assert "dXNlcjpwYXNz" not in persisted
    assert "Basic" not in persisted
    for leaked in (
        "Mufasa",
        "abc123nonce",
        "deadbeef",
        "Digest",
        "CustomScheme",
        "part-one",
        "part-two",
        "part-three",
    ):
        assert leaked not in persisted
    assert "controlled-key" not in persisted
    assert "controlled-pass" not in persisted
    assert "[redacted]" in persisted
    assert "deploy" in persisted


def test_expired_claim_with_malformed_token_never_recovers(
    database: Database, window: CiWindow, port: FakeStatusPort
) -> None:
    """The reviewed reproduction: a non-generated token must not recover."""

    from hermes_orchestrator.ci_window import ReconciliationClaimCorrupt

    window.record_merge(proven())
    port.results[MERGE_A] = running()
    expired = (NOW - timedelta(seconds=100)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_reconciliation_claims("
            "project_key, event_id, identity_json, state, owner_token, "
            "lease_expires_at, decision_json, created_at, updated_at"
            ") VALUES ('demo', 'evt-9', ?, 'claimed', "
            "'not-a-generated-token', ?, NULL, ?, ?)",
            (IDENTITY.as_json(), expired, NOW.isoformat(), NOW.isoformat()),
        )
    with pytest.raises(ReconciliationClaimCorrupt):
        window.reconcile_event("demo", "evt-9", IDENTITY)
    assert port.calls == []
    row = database.execute(
        "SELECT state, owner_token, lease_expires_at "
        "FROM ci_reconciliation_claims "
        "WHERE project_key = 'demo' AND event_id = 'evt-9'"
    ).fetchone()
    assert row["state"] == "claimed"
    assert row["owner_token"] == "not-a-generated-token"
    assert row["lease_expires_at"] == expired


class FakeAuthorizer:
    """Authorizes exactly the reworks it was told about."""

    def __init__(self, bound: dict[tuple[str, str], str] | None = None) -> None:
        self.bound = dict(bound or {})
        self.calls: list[tuple[str, str]] = []

    def authorized_rework(
        self, project_key: str, candidate: CandidateManifest, packet: Any
    ) -> str | None:
        self.calls.append((candidate.status, candidate.candidate_sha))
        return self.bound.get((candidate.candidate_sha, packet.reviewed_sha))


def rework_manifest(
    candidate_sha: str = "7" * 40,
    event_id: str = "evt-rw",
    status: str = "FABLE_REWORK_READY",
) -> CandidateManifest:
    return replace(
        candidate_manifest(),
        status=status,
        candidate_sha=candidate_sha,
        event_id=event_id,
    )


def failed_ledger_state(window: CiWindow, database: Database, merge_sha: str) -> str:
    row = database.execute(
        "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?", (merge_sha,)
    ).fetchone()
    return str(row["state"])


def ledger_snapshot(database: Database) -> tuple[int, list[dict[str, Any]]]:
    """(event count, every ci_merge_ledger row) -- for zero-write proofs."""

    events = database.scalar("SELECT COUNT(*) FROM events")
    rows = database.execute(
        "SELECT * FROM ci_merge_ledger ORDER BY rowid"
    ).fetchall()
    return int(events), [dict(row) for row in rows]


def assert_no_ledger_writes(
    database: Database, before: tuple[int, list[dict[str, Any]]]
) -> None:
    events_before, rows_before = before
    events_after, rows_after = ledger_snapshot(database)
    assert events_after == events_before
    assert rows_after == rows_before


def fail_item_a(window: CiWindow, port: FakeStatusPort) -> None:
    window.record_merge(proven(candidate_branch="feature/eng-10"))
    port.results[MERGE_A] = failed()
    window.reconcile_event("demo", "evt-fail", IDENTITY)


def test_authorized_changed_head_on_failed_branch_is_the_correction(
    window: CiWindow, port: FakeStatusPort, database: Database
) -> None:
    fail_item_a(window, port)
    authorizer = FakeAuthorizer({("7" * 40, CANDIDATE): "corr-1"})
    gate = CircleCiIntakeGate(window, corrections=authorizer)
    ordinary = replace(candidate_manifest(), candidate_sha="7" * 40, event_id="evt-o")
    gate.validate("demo", ordinary)
    assert failed_ledger_state(window, database, MERGE_A) == "failed"
    assert authorizer.calls == [("FABLE_READY", "7" * 40)]
    with pytest.raises(PriorMergeFailed):
        CircleCiIntakeGate(window).validate("demo", rework_manifest())
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_failed_branch_does_not_block_an_unrelated_candidate(
    window: CiWindow, port: FakeStatusPort, database: Database
) -> None:
    fail_item_a(window, port)
    unrelated = replace(
        candidate_manifest(),
        event_id="evt-unrelated",
        branch="feature/eng-11",
        linear_issues=("ENG-11",),
    )

    CircleCiIntakeGate(window).validate("demo", unrelated)

    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_unbound_or_stale_rework_cannot_clear_the_failure(
    window: CiWindow, port: FakeStatusPort, database: Database
) -> None:
    fail_item_a(window, port)
    unbound = FakeAuthorizer({})
    with pytest.raises(PriorMergeFailed):
        CircleCiIntakeGate(window, corrections=unbound).validate(
            "demo", rework_manifest()
        )
    assert failed_ledger_state(window, database, MERGE_A) == "failed"
    # Closing is refused for the wrong branch, the wrong failed SHA, and a
    # non-rework status, and never touches the ledger.
    other_branch = replace(rework_manifest(), branch="feature/eng-11")
    assert (
        window.close_failure_for_rework(
            "demo",
            failed_candidate_sha=CANDIDATE,
            rework=other_branch,
            correction_id="corr-1",
        )
        is False
    )
    assert (
        window.close_failure_for_rework(
            "demo",
            failed_candidate_sha="9" * 40,
            rework=rework_manifest(),
            correction_id="corr-1",
        )
        is False
    )
    with pytest.raises(ValueError, match="only a REWORK_READY candidate"):
        window.close_failure_for_rework(
            "demo",
            failed_candidate_sha=CANDIDATE,
            rework=candidate_manifest(),
            correction_id="corr-1",
        )
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


@pytest.mark.parametrize("rework_status", ["FABLE_REWORK_READY", "REWORK_READY"])
def test_bound_rework_passes_intake_and_closes_exactly_that_failure(
    window: CiWindow, port: FakeStatusPort, database: Database, rework_status: str
) -> None:
    """INFRA-400 slice 2: a rework sealed under either status spelling
    closes its bound failure."""

    fail_item_a(window, port)
    authorizer = FakeAuthorizer({("7" * 40, CANDIDATE): "corr-1"})
    gate = CircleCiIntakeGate(window, corrections=authorizer)
    port.calls.clear()
    gate.validate("demo", rework_manifest(status=rework_status))
    # Passing the gate is not clearing: only post-admission closing is.
    assert failed_ledger_state(window, database, MERGE_A) == "failed"
    assert port.calls == []
    assert (
        window.close_failure_for_rework(
            "demo",
            failed_candidate_sha=CANDIDATE,
            rework=rework_manifest(status=rework_status),
            correction_id="corr-1",
        )
        is True
    )
    row = database.execute(
        "SELECT state, correction_json FROM ci_merge_ledger WHERE merge_sha = ?",
        (MERGE_A,),
    ).fetchone()
    assert row["state"] == "corrected"
    assert json.loads(row["correction_json"]) == {
        "event_id": "evt-rw",
        "rework_sha": "7" * 40,
        "correction_id": "corr-1",
        "issues": ["ENG-10"],
    }
    assert window.stored_failure("demo") is None
    assert window.reconcile_at_intake("demo").kind == "clear"


def test_rework_close_replay_is_idempotent_and_scoped(
    window: CiWindow, port: FakeStatusPort, database: Database
) -> None:
    fail_item_a(window, port)
    assert window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=CANDIDATE,
        rework=rework_manifest(),
        correction_id="c",
    )
    # A second failed item on another branch, failed after the first closed.
    window.record_merge(
        proven(
            merge_sha=MERGE_B,
            pr_number=15,
            candidate_sha="8" * 40,
            candidate_branch="feature/eng-11",
        )
    )
    port.results[MERGE_B] = failed()
    window.reconcile_event(
        "demo", "evt-fail-b", replace(IDENTITY, event_id=None) if False else IDENTITY
    )
    assert failed_ledger_state(window, database, MERGE_B) == "failed"
    # Replaying the first rework's close is idempotent for the same event...
    assert window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=CANDIDATE,
        rework=rework_manifest(),
        correction_id="c",
    )
    # ...refused for a different event, and never touches the other item.
    assert (
        window.close_failure_for_rework(
            "demo",
            failed_candidate_sha=CANDIDATE,
            rework=rework_manifest(event_id="evt-rw-2"),
            correction_id="c",
        )
        is False
    )
    assert failed_ledger_state(window, database, MERGE_B) == "failed"
    assert failed_ledger_state(window, database, MERGE_A) == "corrected"


# --- explicit per-project CI policy ------------------------------------------


def policy_window(
    database: Database, port: FakeStatusPort, policies: dict[str, str]
) -> CiWindow:
    return CiWindow(
        database=database,
        status=port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda project_key: policies.get(project_key, "circleci"),
    )


def quiet_proven(merge_sha: str, pr_number: int) -> ProvenMerge:
    return replace(
        proven(merge_sha=merge_sha, pr_number=pr_number), project_key="quiet"
    )


def test_no_ci_project_resolves_durably_with_zero_calls(
    database: Database, port: FakeStatusPort
) -> None:
    window = policy_window(database, port, {"quiet": "none"})
    window.record_merge(quiet_proven(MERGE_A, 14))
    window.record_merge(quiet_proven(MERGE_B, 15))
    assert len(window.unresolved_items("quiet")) == 2

    decision = window.reconcile_event("quiet", "evt-q1", IDENTITY)

    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A, MERGE_B)
    assert port.calls == []
    rows = database.execute(
        "SELECT merge_sha, state, reason FROM ci_merge_ledger "
        "WHERE project_key = 'quiet' ORDER BY recorded_at, rowid"
    ).fetchall()
    assert [tuple(row) for row in rows] == [
        (MERGE_A, "resolved", "ci_not_configured"),
        (MERGE_B, "resolved", "ci_not_configured"),
    ]
    assert window.unresolved_items("quiet") == ()
    assert window.has_capacity("quiet") is True


def test_existing_unresolved_rows_reopen_a_full_window_for_no_ci(
    database: Database, port: FakeStatusPort
) -> None:
    """Rows recorded while the policy was circleci reopen once declared none."""

    before = policy_window(database, port, {})
    before.record_merge(proven(merge_sha=MERGE_A))
    before.record_merge(proven(merge_sha=MERGE_B, pr_number=15))
    port.results[MERGE_A] = CircleCiError("CircleCI request returned status 404")
    port.results[MERGE_B] = CircleCiError("CircleCI request returned status 404")
    assert before.reconcile_event("demo", "evt-1", IDENTITY).kind == (
        "deferred_window_full"
    )
    assert port.calls == [(SLUG, "main", MERGE_A), (SLUG, "main", MERGE_B)]
    port.calls.clear()

    declared = policy_window(database, port, {"demo": "none"})
    decision = declared.reconcile_event("demo", "evt-2", IDENTITY)
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A, MERGE_B)
    assert port.calls == []
    gate = CircleCiIntakeGate(declared)
    gate.validate("demo", candidate_manifest())
    assert port.calls == []


def test_circleci_404_stays_unresolved_for_circleci_projects(
    database: Database, port: FakeStatusPort
) -> None:
    window = policy_window(database, port, {"demo": "circleci"})
    window.record_merge(proven(merge_sha=MERGE_A))
    port.results[MERGE_A] = CircleCiError("CircleCI request returned status 404")
    decision = window.reconcile_event("demo", "evt-1", IDENTITY)
    assert decision.kind == "clear"
    assert decision.resolved == ()
    assert [item.merge_sha for item in window.unresolved_items("demo")] == [MERGE_A]
    assert port.calls == [(SLUG, "main", MERGE_A)]


def test_mixed_projects_are_isolated_by_policy(
    database: Database, port: FakeStatusPort
) -> None:
    window = policy_window(database, port, {"demo": "circleci", "quiet": "none"})
    window.record_merge(proven(merge_sha=MERGE_A))
    window.record_merge(quiet_proven(MERGE_B, 15))
    port.results[MERGE_A] = CircleCiError("CircleCI request returned status 404")

    assert window.reconcile_event("quiet", "evt-q", IDENTITY).resolved == (MERGE_B,)
    assert port.calls == []
    demo = window.reconcile_event("demo", "evt-d", IDENTITY)
    assert demo.resolved == ()
    assert port.calls == [(SLUG, "main", MERGE_A)]
    assert [item.merge_sha for item in window.unresolved_items("demo")] == [MERGE_A]
    assert window.unresolved_items("quiet") == ()


def test_no_ci_replay_is_idempotent_and_silent(
    database: Database, port: FakeStatusPort
) -> None:
    window = policy_window(database, port, {"quiet": "none"})
    window.record_merge(quiet_proven(MERGE_A, 14))
    first = window.reconcile_event("quiet", "evt-q1", IDENTITY)
    replay = window.reconcile_event("quiet", "evt-q1", IDENTITY)
    assert (first.kind, replay.kind) == ("clear", "clear")
    assert port.calls == []
    assert database.scalar(
        "SELECT count(*) FROM ci_merge_ledger WHERE state = 'resolved'"
    ) == 1
    # A later merge on the no-CI project is resolved at the next boundary,
    # so the window is never permanently consumed.
    window.record_merge(quiet_proven(MERGE_B, 15))
    window.record_merge(quiet_proven(MERGE_C, 16))
    assert window.has_capacity("quiet") is False
    assert window.reconcile_event("quiet", "evt-q2", IDENTITY).kind == "clear"
    assert window.has_capacity("quiet") is True


def test_unknown_ci_policy_fails_closed(
    database: Database, port: FakeStatusPort
) -> None:
    window = policy_window(database, port, {"demo": "github"})
    window.record_merge(proven(merge_sha=MERGE_A))
    with pytest.raises(ValueError, match="CI policy"):
        window.reconcile_event("demo", "evt-1", IDENTITY)
    assert port.calls == []


# --- INFRA-249 (Reviewer CI custody, A2) -------------------------------------


def test_failed_items_lists_failed_rows_in_recording_order(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    items = window.failed_items("demo")
    assert [item.merge_sha for item in items] == [MERGE_A]
    assert items[0].pr_number == 14
    assert items[0].repository == REPOSITORY

    # Scoped to its own project: an unrelated project sees nothing.
    assert window.failed_items("other-project") == ()


def test_failure_packet_is_none_until_a_failure_is_recorded(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    assert window.failure_packet("demo", MERGE_A) is None

    window.record_merge(proven(MERGE_A, pr_number=14))
    assert window.failure_packet("demo", MERGE_A) is None  # still unresolved

    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    packet = window.failure_packet("demo", MERGE_A)
    assert packet is not None
    assert packet.reviewed_sha == CANDIDATE
    assert packet.required_tests


def test_failure_packet_survives_a_later_state_transition(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """``packet_json`` is written once, at the moment of failure, and
    stays readable through ``failure_packet`` even after the row moves
    on (``mark_corrected`` here; a reviewer repair or successor
    supersession would carry it the same way)."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    window.mark_corrected("demo", MERGE_A)

    packet = window.failure_packet("demo", MERGE_A)
    assert packet is not None
    assert packet.reviewed_sha == CANDIDATE


def test_bind_reviewer_repair_in_closes_the_failure_and_opens_the_corrective(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    corrective = proven(
        MERGE_B,
        pr_number=15,
        candidate_sha="9" * 40,
        candidate_branch="feature/eng-9-repair",
    )
    with database.transaction() as connection:
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=corrective,
        )

    rows = database.execute(
        "SELECT merge_sha, state, correction_json FROM ci_merge_ledger "
        "ORDER BY recorded_at, rowid"
    ).fetchall()
    by_sha = {row["merge_sha"]: row for row in rows}
    assert by_sha[MERGE_A]["state"] == "corrected"
    assert json.loads(by_sha[MERGE_A]["correction_json"]) == {
        "kind": "reviewer_ci_repair",
        "corrective_merge_sha": MERGE_B,
        "pr_number": 15,
    }
    assert by_sha[MERGE_B]["state"] == "unresolved"
    assert window.unresolved_items("demo") == (
        UnresolvedMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=15,
            merge_sha=MERGE_B,
            integration_branch="main",
            candidate_sha="9" * 40,
            candidate_branch="feature/eng-9-repair",
            recorded_at=NOW.isoformat(),
        ),
    )
    # The convenience wrapper opens its own transaction and is refused
    # identically the second time (the failed row is no longer 'failed').
    with pytest.raises(ValueError, match="not a failed CI item"):
        window.bind_reviewer_repair(
            "demo", failed_merge_sha=MERGE_A, corrective=corrective
        )


def test_bind_reviewer_repair_in_refuses_a_row_that_is_not_failed(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))  # stays 'unresolved'
    events_before = database.scalar("SELECT COUNT(*) FROM events")
    ledger_before = database.execute(
        "SELECT * FROM ci_merge_ledger ORDER BY rowid"
    ).fetchall()

    corrective = proven(MERGE_B, pr_number=15, candidate_sha="9" * 40)
    with (
        pytest.raises(ValueError, match="not a failed CI item"),
        database.transaction() as connection,
    ):
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=corrective,
        )

    # Zero writes: the caller's own transaction rolled the fresh
    # corrective insert back too.
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    ledger_after = database.execute(
        "SELECT * FROM ci_merge_ledger ORDER BY rowid"
    ).fetchall()
    assert [dict(row) for row in ledger_after] == [dict(row) for row in ledger_before]


def test_bind_reviewer_repair_in_rejects_a_conflicting_identity(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    # MERGE_B already exists with a DIFFERENT identity (a distinct,
    # ordinary merged item) before the repair is bound.
    window.record_merge(proven(MERGE_B, pr_number=99, candidate_sha="3" * 40))

    conflicting = proven(MERGE_B, pr_number=15, candidate_sha="9" * 40)
    with (
        pytest.raises(ValueError, match="different identity"),
        database.transaction() as connection,
    ):
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=conflicting,
        )
    # Refused before the failed row's CAS: MERGE_A is still 'failed'.
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_supersede_never_consumes_a_reviewer_repair_bound_to_a_different_failure(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """INFRA-249 (A2) correction: Sol's own reviewer-repair corrective for
    one failure (A) must never be silently consumed as a generic
    'successful successor' that closes a totally unrelated LATER
    failure (B) on the same branch, just because it happens to be the
    newest unresolved head there."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    # An unrelated candidate B merges while A's failure is outstanding
    # (acceptance criterion 5: a failed branch never blocks an
    # unrelated issue branch).
    window.record_merge(
        proven(
            MERGE_B,
            pr_number=15,
            candidate_sha="5" * 40,
            candidate_branch="feature/eng-20",
        )
    )

    # Sol repairs A with corrective C -- bound explicitly, AFTER B
    # already landed in the ledger, so C's rowid is newer than B's.
    with database.transaction() as connection:
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=proven(
                MERGE_C,
                pr_number=16,
                candidate_sha="6" * 40,
                candidate_branch="feature/eng-9-repair",
            ),
        )

    # Now B itself fails CircleCI.
    port.results[MERGE_B] = failed()
    port.results[MERGE_C] = running()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    assert decision.packet is not None
    assert decision.packet.reviewed_sha == "5" * 40

    # A further reconcile pass must not silently close B by treating C
    # -- earmarked for A -- as B's successor.
    decision2 = window.reconcile_at_intake("demo")
    assert decision2.kind == "blocked_prior_failure"
    assert decision2.packet is not None
    assert decision2.packet.reviewed_sha == "5" * 40

    rows = database.execute(
        "SELECT merge_sha, state, correction_json FROM ci_merge_ledger "
        "ORDER BY recorded_at, rowid"
    ).fetchall()
    by_sha = {row["merge_sha"]: row for row in rows}
    assert by_sha[MERGE_A]["state"] == "corrected"
    assert by_sha[MERGE_B]["state"] == "failed"
    assert by_sha[MERGE_C]["state"] == "unresolved"
    assert json.loads(by_sha[MERGE_A]["correction_json"]) == {
        "kind": "reviewer_ci_repair",
        "corrective_merge_sha": MERGE_C,
        "pr_number": 16,
    }


def test_supersede_still_closes_an_ordinary_unrelated_successor(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """Contrast case: with NO reviewer-repair binding involved, an
    ordinary newer unresolved head on the same branch still supersedes
    an older failure exactly as before this correction (see
    ``test_later_successful_integration_merge_clears_prior_failure``)."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    window.record_merge(
        proven(
            MERGE_B,
            pr_number=15,
            candidate_sha="5" * 40,
            candidate_branch="feature/eng-10",
        )
    )
    port.results[MERGE_B] = success()

    decision = window.reconcile_at_intake("demo")

    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_B,)
    assert failed_ledger_state(window, database, MERGE_A) == "corrected"


def insert_corrected_ledger_row(
    database: Database,
    *,
    merge_sha: str,
    pr_number: int,
    candidate_sha: str,
    corrective_merge_sha: str,
    kind: str = "reviewer_ci_repair",
) -> None:
    """Manufacture a ``corrected`` row with an explicit forward binding,
    bypassing every ``CiWindow`` write path -- the only way to build the
    otherwise-unreachable shapes (a pre-existing forward pointer, a
    manufactured cycle) :meth:`CiWindow.resolve_lineage` and the
    bind-time cycle guard must still handle safely."""

    binding: dict[str, Any] = {"kind": kind}
    if kind == "reviewer_ci_repair":
        binding["corrective_merge_sha"] = corrective_merge_sha
        binding["pr_number"] = 1
    else:
        binding["merge_sha"] = corrective_merge_sha
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger("
            "project_key, merge_sha, repository, pr_number, "
            "integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, correction_json, recorded_at, "
            "updated_at) VALUES ('demo', ?, ?, ?, 'main', ?, "
            "'feature/manufactured', 'corrected', NULL, NULL, ?, ?, ?)",
            (
                merge_sha,
                REPOSITORY,
                pr_number,
                candidate_sha,
                json.dumps(binding, sort_keys=True, separators=(",", ":")),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def test_bind_reviewer_repair_in_refuses_a_self_corrective(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """Reviewer packet 3: supplying the failed merge/head/PR as its own
    corrective must never succeed -- it proves nothing was fixed."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    before = ledger_snapshot(database)

    same_merge_head_pr = proven(MERGE_A, pr_number=14)
    with (
        pytest.raises(ValueError, match="own corrective"),
        database.transaction() as connection,
    ):
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=same_merge_head_pr,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_bind_reviewer_repair_in_refuses_the_same_candidate_sha(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14, candidate_sha=CANDIDATE))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    before = ledger_snapshot(database)

    # A fresh merge sha and PR, but the SAME reviewed candidate sha as
    # the failed item -- it cannot be its own fix either.
    corrective = proven(MERGE_B, pr_number=15, candidate_sha=CANDIDATE)
    with (
        pytest.raises(ValueError, match="same candidate sha"),
        database.transaction() as connection,
    ):
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=corrective,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_bind_reviewer_repair_in_refuses_the_same_pr_number(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    before = ledger_snapshot(database)

    corrective = proven(MERGE_B, pr_number=14, candidate_sha="9" * 40)
    with (
        pytest.raises(ValueError, match="same pull request"),
        database.transaction() as connection,
    ):
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=corrective,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_bind_reviewer_repair_in_refuses_a_corrective_already_in_the_ledger(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """A merge already recorded -- here, under the IDENTICAL identity a
    reviewer-repair bind would otherwise (idempotently) re-insert -- can
    never also be freshly bound as this failure's corrective: a merge is
    a corrective at most once."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    window.record_merge(
        proven(
            MERGE_B,
            pr_number=15,
            candidate_sha="9" * 40,
            candidate_branch="feature/eng-9-repair",
        )
    )
    before = ledger_snapshot(database)

    identical = proven(
        MERGE_B,
        pr_number=15,
        candidate_sha="9" * 40,
        candidate_branch="feature/eng-9-repair",
    )
    with (
        pytest.raises(ValueError, match="cannot be used as a corrective twice"),
        database.transaction() as connection,
    ):
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=identical,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_bind_reviewer_repair_in_refuses_a_cyclic_binding(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """Reviewer packet 3: proven, cycle-safe traversal, not just an
    identity check. MERGE_C is manufactured (direct SQL -- no ordinary
    write path builds this) as already ``corrected`` with a forward
    binding straight back to the failed row; binding it as MERGE_A's
    own corrective would close the loop."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    insert_corrected_ledger_row(
        database,
        merge_sha=MERGE_C,
        pr_number=50,
        candidate_sha="8" * 40,
        corrective_merge_sha=MERGE_A,
    )
    before = ledger_snapshot(database)

    corrective = proven(MERGE_C, pr_number=51, candidate_sha="7" * 40)
    with (
        pytest.raises(ValueError, match="cyclic repair lineage"),
        database.transaction() as connection,
    ):
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=corrective,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def build_repair_chain(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """A(failed) -> corrected via B(reviewer_ci_repair) -> B fails ->
    corrected via C(reviewer_ci_repair) -> C resolves. Shared by the
    ``resolve_lineage``/``originating_failure`` forward- and
    backward-chain tests."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    with database.transaction() as connection:
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=proven(
                MERGE_B,
                pr_number=15,
                candidate_sha="9" * 40,
                candidate_branch="feature/eng-9-repair",
            ),
        )

    port.results[MERGE_B] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    with database.transaction() as connection:
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_B,
            corrective=proven(
                MERGE_C,
                pr_number=16,
                candidate_sha="6" * 40,
                candidate_branch="feature/eng-9-repair-2",
            ),
        )

    port.results[MERGE_C] = success()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_C,)


def test_resolve_lineage_follows_chained_reviewer_repairs_to_resolved(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    build_repair_chain(database, port, window)

    resolution = window.resolve_lineage("demo", MERGE_A)

    assert resolution == LineageResolution(
        origin=MERGE_A,
        terminal=MERGE_C,
        terminal_state="resolved",
        chain=(MERGE_A, MERGE_B, MERGE_C),
        kind_chain=("reviewer_ci_repair", "reviewer_ci_repair"),
    )


def test_resolve_lineage_stops_at_a_failed_successor(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    with database.transaction() as connection:
        window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_A,
            corrective=proven(
                MERGE_B,
                pr_number=15,
                candidate_sha="9" * 40,
                candidate_branch="feature/eng-9-repair",
            ),
        )
    port.results[MERGE_B] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    resolution = window.resolve_lineage("demo", MERGE_A)

    assert resolution == LineageResolution(
        origin=MERGE_A,
        terminal=MERGE_B,
        terminal_state="failed",
        chain=(MERGE_A, MERGE_B),
        kind_chain=("reviewer_ci_repair",),
    )


def test_resolve_lineage_follows_a_successful_successor(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    window.record_merge(
        proven(
            MERGE_B,
            pr_number=15,
            candidate_sha="5" * 40,
            candidate_branch="feature/eng-10",
        )
    )
    port.results[MERGE_B] = success()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_B,)

    resolution = window.resolve_lineage("demo", MERGE_A)

    assert resolution == LineageResolution(
        origin=MERGE_A,
        terminal=MERGE_B,
        terminal_state="resolved",
        chain=(MERGE_A, MERGE_B),
        kind_chain=("successful_successor",),
    )


def test_resolve_lineage_reports_a_manufactured_cycle_without_hanging(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    insert_corrected_ledger_row(
        database,
        merge_sha=MERGE_A,
        pr_number=14,
        candidate_sha=CANDIDATE,
        corrective_merge_sha=MERGE_B,
    )
    insert_corrected_ledger_row(
        database,
        merge_sha=MERGE_B,
        pr_number=15,
        candidate_sha="9" * 40,
        corrective_merge_sha=MERGE_A,
    )

    resolution = window.resolve_lineage("demo", MERGE_A)

    assert resolution.origin == MERGE_A
    assert resolution.terminal_state == "cycle"
    assert resolution.chain == (MERGE_A, MERGE_B)
    assert resolution.kind_chain == ("reviewer_ci_repair",)


def test_originating_failure_walks_backward_through_the_chain(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """A is the earliest failure a repair chain ultimately serves;
    ``originating_failure`` of any later link in the chain finds it, and
    ``originating_failure`` of A itself -- already the earliest ancestor
    -- is documented and asserted here as ``None``: there is no earlier
    failure for A to name."""

    build_repair_chain(database, port, window)

    assert window.originating_failure("demo", MERGE_C) == MERGE_A
    assert window.originating_failure("demo", MERGE_B) == MERGE_A
    assert window.originating_failure("demo", MERGE_A) is None


def test_repair_successor_and_lineage_do_not_follow_a_fable_rework(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """Reviewer packet 3 / required test: a Fable-rework binding (kind
    from :meth:`CiWindow.close_failure_for_rework`) has no ``kind`` key
    at all and is never a followable lineage hop -- it must not be
    followed, forward or backward."""

    fail_item_a(window, port)
    closed = window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=CANDIDATE,
        rework=rework_manifest(),
        correction_id="corr-1",
    )
    assert closed is True

    assert window.repair_successor("demo", MERGE_A) is None
    assert window.resolve_lineage("demo", MERGE_A) == LineageResolution(
        origin=MERGE_A,
        terminal=MERGE_A,
        terminal_state="corrected",
        chain=(MERGE_A,),
        kind_chain=(),
    )
    assert window.originating_failure("demo", MERGE_A) is None


CUSTODY_BRANCH = "feature/1all-3283"


def seed_unresolved_origin_via_successor(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """A(failed) -> corrected via B(successful_successor) -> B stays
    ``unresolved`` forever: the CircleCI adapter classifies B's check
    nonterminal (here, ``running``), so B never itself reaches
    ``failed`` and no repair wake is ever registered for it (a wake
    only ever registers on a 'failed' transition -- see
    ``CiSettlementTick``). This is the exact INFRA-364/PR2 shape:
    aggregate merge A is 'corrected' with a ``successful_successor``
    binding to B, and B is the real, still-``unresolved`` CI failure
    ``bind_custody_repair_in`` binds a corrective onto. Shared by every
    ``bind_custody_repair_in`` test below."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    window.record_merge(
        proven(
            MERGE_B,
            pr_number=15,
            candidate_sha="5" * 40,
            candidate_branch="feature/eng-10",
        )
    )
    port.results[MERGE_B] = running()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.unresolved == (MERGE_B,)
    assert failed_ledger_state(window, database, MERGE_A) == "corrected"
    assert failed_ledger_state(window, database, MERGE_B) == "unresolved"


def custody_corrective(
    merge_sha: str = MERGE_C,
    pr_number: int = 99,
    candidate_sha: str = "7" * 40,
) -> ProvenMerge:
    return proven(
        merge_sha,
        pr_number=pr_number,
        candidate_sha=candidate_sha,
        candidate_branch=CUSTODY_BRANCH,
    )


def bind_custody(
    database: Database,
    window: CiWindow,
    *,
    unresolved_merge_sha: str = MERGE_B,
    corrective: ProvenMerge,
    custody_pr_number: int | None = None,
    custody_head_sha: str | None = None,
    custody_repository: str | None = None,
    custody_branch: str | None = None,
) -> None:
    with database.transaction() as connection:
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=unresolved_merge_sha,
            corrective=corrective,
            custody_pr_number=(
                corrective.pr_number
                if custody_pr_number is None
                else custody_pr_number
            ),
            custody_head_sha=(
                corrective.candidate_sha
                if custody_head_sha is None
                else custody_head_sha
            ),
            custody_repository=(
                corrective.repository
                if custody_repository is None
                else custody_repository
            ),
            custody_branch=(
                corrective.candidate_branch
                if custody_branch is None
                else custody_branch
            ),
        )


def test_bind_custody_repair_in_closes_the_unresolved_origin_and_opens_the_corrective(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)

    corrective = custody_corrective()
    bind_custody(database, window, corrective=corrective)

    rows = database.execute(
        "SELECT merge_sha, state, correction_json FROM ci_merge_ledger "
        "ORDER BY recorded_at, rowid"
    ).fetchall()
    by_sha = {row["merge_sha"]: dict(row) for row in rows}
    assert by_sha[MERGE_A]["state"] == "corrected"
    assert json.loads(by_sha[MERGE_A]["correction_json"]) == {
        "kind": "successful_successor",
        "merge_sha": MERGE_B,
    }
    assert by_sha[MERGE_B]["state"] == "corrected"
    assert json.loads(by_sha[MERGE_B]["correction_json"]) == {
        "kind": "reviewer_ci_repair",
        "corrective_merge_sha": MERGE_C,
        "pr_number": 99,
        "custody": {
            "pr_number": 99,
            "head_sha": "7" * 40,
            "origin_state": "unresolved",
        },
    }
    assert by_sha[MERGE_C]["state"] == "unresolved"
    assert window.unresolved_items("demo") == (
        UnresolvedMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=99,
            merge_sha=MERGE_C,
            integration_branch="main",
            candidate_sha="7" * 40,
            candidate_branch=CUSTODY_BRANCH,
            recorded_at=NOW.isoformat(),
        ),
    )


def test_bind_custody_repair_in_lineage_resolves_after_the_corrective_settles(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    corrective = custody_corrective()
    bind_custody(database, window, corrective=corrective)

    # ``resolve_lineage`` of the very first origin in the whole chain
    # (A) follows A -> B(successful_successor) -> C(reviewer_ci_repair,
    # the custody binding) all the way to its current terminal: C,
    # still unresolved.
    resolution = window.resolve_lineage("demo", MERGE_A)
    assert resolution == LineageResolution(
        origin=MERGE_A,
        terminal=MERGE_C,
        terminal_state="unresolved",
        chain=(MERGE_A, MERGE_B, MERGE_C),
        kind_chain=("successful_successor", "reviewer_ci_repair"),
    )

    # The corrective settles green through the SAME existing settlement
    # API every ordinary merged item settles through -- no wake, no
    # special custody-aware resolution path.
    port.results[MERGE_C] = success()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_C,)
    assert failed_ledger_state(window, database, MERGE_C) == "resolved"

    resolution_after = window.resolve_lineage("demo", MERGE_A)
    assert resolution_after == LineageResolution(
        origin=MERGE_A,
        terminal=MERGE_C,
        terminal_state="resolved",
        chain=(MERGE_A, MERGE_B, MERGE_C),
        kind_chain=("successful_successor", "reviewer_ci_repair"),
    )
    # And the origin's OWN lineage (starting at B, the item actually
    # bound) resolves identically.
    assert window.resolve_lineage("demo", MERGE_B) == LineageResolution(
        origin=MERGE_B,
        terminal=MERGE_C,
        terminal_state="resolved",
        chain=(MERGE_B, MERGE_C),
        kind_chain=("reviewer_ci_repair",),
    )


def test_bind_custody_repair_in_refuses_a_self_corrective(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)

    same = proven(MERGE_B, pr_number=15, candidate_sha="5" * 40)
    with (
        pytest.raises(ValueError, match="own corrective"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=same,
            custody_pr_number=15,
            custody_head_sha="5" * 40,
            custody_repository=REPOSITORY,
            custody_branch="feature/eng-10",
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_B) == "unresolved"


def test_bind_custody_repair_in_refuses_a_different_project(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)

    foreign = replace(custody_corrective(), project_key="other")
    with (
        pytest.raises(ValueError, match="different project"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=foreign,
            custody_pr_number=foreign.pr_number,
            custody_head_sha=foreign.candidate_sha,
            custody_repository=foreign.repository,
            custody_branch=foreign.candidate_branch,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_B) == "unresolved"


def test_bind_custody_repair_in_refuses_a_missing_origin(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    before = ledger_snapshot(database)
    corrective = custody_corrective()

    with (
        pytest.raises(ValueError, match="not recorded in the ledger"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_A,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)


def test_bind_custody_repair_in_refuses_a_failed_origin_naming_the_wake_path(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """The 'unresolved forever, never failed' shape is exactly what this
    method exists for; a genuinely ``failed`` row must still route
    through ``bind_reviewer_repair_in`` / the ordinary wake-bound
    ``ci-repair-merged`` path, never this one."""

    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = failed()
    assert window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    before = ledger_snapshot(database)

    corrective = custody_corrective()
    with (
        pytest.raises(ValueError, match="use bind_reviewer_repair_in"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_A,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_A) == "failed"


def test_bind_custody_repair_in_refuses_a_resolved_origin(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    window.record_merge(proven(MERGE_A, pr_number=14))
    port.results[MERGE_A] = success()
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A,)
    before = ledger_snapshot(database)

    corrective = custody_corrective()
    with (
        pytest.raises(ValueError, match="already resolved"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_A,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_A) == "resolved"


def test_bind_custody_repair_in_refuses_an_already_corrected_origin(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)

    # A is already 'corrected' (via its own successful_successor
    # binding to B, set up by the seed) -- a second, unrelated custody
    # bind naming A as the origin must refuse distinctly from every
    # other origin-state refusal.
    corrective = custody_corrective()
    with (
        pytest.raises(ValueError, match="already corrected"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_A,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)


def test_bind_custody_repair_in_refuses_pr_number_drift(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)
    corrective = custody_corrective()

    with (
        pytest.raises(ValueError, match="not the custody-bound pull request"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number + 1,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)


def test_bind_custody_repair_in_refuses_repository_drift(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)
    corrective = custody_corrective()

    with (
        pytest.raises(ValueError, match="does not match the custody-bound repository"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository="j-paterson/other-repo",
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)


def test_bind_custody_repair_in_refuses_branch_drift(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)
    corrective = custody_corrective()

    with (
        pytest.raises(ValueError, match="does not match the custody-bound branch"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch="feature/other-branch",
        )

    assert_no_ledger_writes(database, before)


def test_bind_custody_repair_in_refuses_head_sha_drift(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """``custody_head_sha`` names the exact finalized head; any drift
    from ``corrective.candidate_sha`` -- even a merge that otherwise
    matches PR, repository, and branch -- refuses."""

    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)
    corrective = custody_corrective()

    with (
        pytest.raises(
            ValueError, match="does not match the custody-bound finalized head"
        ),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha="8" * 40,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)


def test_bind_custody_repair_in_refuses_the_same_candidate_sha_as_origin(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)

    corrective = custody_corrective(candidate_sha="5" * 40)  # == B's candidate_sha
    with (
        pytest.raises(ValueError, match="same candidate sha"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_B) == "unresolved"


def test_bind_custody_repair_in_refuses_the_same_pr_number_as_origin(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    before = ledger_snapshot(database)

    corrective = custody_corrective(pr_number=15)  # == B's pr_number
    with (
        pytest.raises(ValueError, match="same pull request"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_B) == "unresolved"


def test_bind_custody_repair_in_refuses_a_cyclic_binding(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    insert_corrected_ledger_row(
        database,
        merge_sha=MERGE_C,
        pr_number=50,
        candidate_sha="8" * 40,
        corrective_merge_sha=MERGE_B,
    )
    before = ledger_snapshot(database)

    corrective = custody_corrective(pr_number=51, candidate_sha="9" * 40)
    with (
        pytest.raises(ValueError, match="cyclic repair lineage"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_B) == "unresolved"


def test_bind_custody_repair_in_refuses_a_corrective_already_in_the_ledger(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    seed_unresolved_origin_via_successor(database, port, window)
    window.record_merge(
        proven(
            MERGE_C,
            pr_number=50,
            candidate_sha="8" * 40,
            candidate_branch="feature/unrelated",
        )
    )
    before = ledger_snapshot(database)

    identical = proven(
        MERGE_C,
        pr_number=50,
        candidate_sha="8" * 40,
        candidate_branch="feature/unrelated",
    )
    with (
        pytest.raises(ValueError, match="cannot be used as a corrective twice"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=identical,
            custody_pr_number=identical.pr_number,
            custody_head_sha=identical.candidate_sha,
            custody_repository=identical.repository,
            custody_branch=identical.candidate_branch,
        )

    assert_no_ledger_writes(database, before)
    assert failed_ledger_state(window, database, MERGE_B) == "unresolved"


def test_bind_custody_repair_in_replay_after_commit_refuses(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """Calling again with the IDENTICAL corrective after a prior commit
    refuses -- zero further writes -- exactly as
    ``bind_reviewer_repair_in``'s own replay is refused: by the origin
    row no longer being in the state this method requires (here,
    'unresolved'; there, 'failed'), reached before the corrective's own
    already-recorded identity is ever consulted a second time."""

    seed_unresolved_origin_via_successor(database, port, window)
    corrective = custody_corrective()
    bind_custody(database, window, corrective=corrective)
    before = ledger_snapshot(database)

    with (
        pytest.raises(ValueError, match="already corrected"),
        database.transaction() as connection,
    ):
        window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=MERGE_B,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )

    assert_no_ledger_writes(database, before)


def _packet_for(merge: ProvenMerge) -> CorrectionPacket:
    """A stored-shape CI failure packet binding exactly ``merge``'s
    reviewed candidate identity."""

    return CorrectionPacket(
        severity="Critical",
        repository=merge.repository,
        branch=merge.candidate_branch,
        pr_number=merge.pr_number,
        reviewed_sha=merge.candidate_sha,
        evidence=f"merge {merge.merge_sha}: workflow build-test failed",
        acceptance_criterion="CircleCI workflows succeed on the integration branch",
        required_correction=(
            "Fix the CircleCI failure and deliver a corrected candidate"
        ),
        required_tests=("CircleCI: re-run the failed workflow to success",),
    )


def test_one_rework_closes_exactly_its_own_escalated_failure_and_leaves_the_sibling(
    window: CiWindow, database: Database
) -> None:
    # Operator review (correction f8413e18 packet 2): two ledger-only
    # failed repairs escalated to the SAME origin lane carry distinct
    # correction ids. A rework authorized by one correction closes exactly
    # that failure; the sibling stays failed. Replaying the same event is
    # idempotent; a foreign correction id closes nothing.
    origin = proven(merge_sha="a" * 40, candidate_sha="1" * 40, pr_number=14)
    window.record_merge(origin)
    first = proven(
        merge_sha="b" * 40,
        candidate_sha="2" * 40,
        candidate_branch="fix/eng-10-ci-1",
        pr_number=15,
    )
    second = proven(
        merge_sha="c" * 40,
        candidate_sha="3" * 40,
        candidate_branch="fix/eng-10-ci-2",
        pr_number=16,
    )
    for merge in (first, second):
        window.record_merge(merge)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE ci_merge_ledger SET state = 'failed', packet_json = ? "
                "WHERE merge_sha = ?",
                (
                    json.dumps(_packet_to_dict(_packet_for(merge))),
                    merge.merge_sha,
                ),
            )
    packet = _packet_for(origin)
    with database.transaction() as connection:
        for merge, correction_id in ((first, "corr-1"), (second, "corr-2")):
            window.bind_failure_to_origin_lane_in(
                connection,
                "demo",
                merge.merge_sha,
                origin_merge_sha=origin.merge_sha,
                origin_branch=origin.candidate_branch,
                origin_candidate_sha=origin.candidate_sha,
                packet=packet,
                correction_id=correction_id,
            )
    rework = replace(
        candidate_manifest(),
        status="FABLE_REWORK_READY",
        candidate_sha="7" * 40,
        branch=origin.candidate_branch,
        event_id="evt-rw-1",
    )
    events_before, rows_before = ledger_snapshot(database)

    # A foreign correction id closes nothing.
    assert not window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=origin.candidate_sha,
        rework=rework,
        correction_id="corr-9",
    )
    assert ledger_snapshot(database) == (events_before, rows_before)

    assert window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=origin.candidate_sha,
        rework=rework,
        correction_id="corr-1",
    )
    assert failed_ledger_state(window, database, first.merge_sha) == "corrected"
    assert failed_ledger_state(window, database, second.merge_sha) == "failed"
    closed = json.loads(
        database.execute(
            "SELECT correction_json FROM ci_merge_ledger WHERE merge_sha = ?",
            (first.merge_sha,),
        ).fetchone()["correction_json"]
    )
    assert closed["correction_id"] == "corr-1" and closed["event_id"] == "evt-rw-1"
    # Idempotent replay of the SAME event: true, no further writes.
    after_first = ledger_snapshot(database)
    assert window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=origin.candidate_sha,
        rework=rework,
        correction_id="corr-1",
    )
    assert ledger_snapshot(database) == after_first
    # A different event under the same correction is not that closure.
    assert not window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=origin.candidate_sha,
        rework=replace(rework, event_id="evt-rw-other"),
        correction_id="corr-1",
    )
    assert ledger_snapshot(database) == after_first


# --- INFRA-333: multiple required CI authorities ---------------------------


@pytest.fixture
def github_port() -> FakeStatusPort:
    return FakeStatusPort()


@pytest.fixture
def multi_window(
    database: Database, port: FakeStatusPort, github_port: FakeStatusPort
) -> CiWindow:
    return CiWindow(
        database=database,
        status=port,
        github_status=github_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: ("circleci", "github_actions"),
    )


def gh_success() -> CiCheck:
    return CiCheck(outcome="success", reason="all check runs succeeded")


def gh_pending() -> CiCheck:
    return CiCheck(outcome="nonterminal", reason="check Lint in_progress")


def gh_missing(sha: str = MERGE_A) -> CiCheck:
    return CiCheck(outcome="nonterminal", reason=f"no check runs for {sha}")


def gh_failure(run_id: int = 99) -> CiCheck:
    return CiCheck(
        outcome="failure",
        reason="check Lint failure",
        evidence=(
            f"check Lint run {run_id} "
            "https://github.com/j-paterson/demo/actions/runs/99 failure",
        ),
    )


def test_github_failure_with_circleci_success_fails_naming_github_actions(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    """A successful CircleCI preview never masks a red GitHub Actions run."""

    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = gh_failure()
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    packet = decision.packet
    assert packet is not None
    assert "GitHub Actions" in packet.evidence
    assert "99" in packet.evidence
    assert port.calls == [(SLUG, "main", MERGE_A)]
    assert github_port.calls == [(REPOSITORY, "main", MERGE_A)]


def test_circleci_failure_with_github_success_fails_naming_circleci(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    """The inverse: a green GitHub Actions run never masks a red CircleCI."""

    multi_window.record_merge(proven())
    port.results[MERGE_A] = failed()
    github_port.results[MERGE_A] = gh_success()
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    packet = decision.packet
    assert packet is not None
    assert "CircleCI" in packet.evidence
    assert "build-test" in packet.evidence


def test_manually_held_circleci_preview_never_masks_a_github_failure(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    """A CircleCI preview stuck on manual approval (never a failure itself)
    still must not hide a terminal GitHub Actions failure."""

    multi_window.record_merge(proven())
    port.results[MERGE_A] = running()
    github_port.results[MERGE_A] = gh_failure()
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    assert decision.packet is not None
    assert "GitHub Actions" in decision.packet.evidence


def test_mixed_pending_stays_unresolved(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = gh_pending()
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == ()
    assert decision.unresolved == (MERGE_A,)


def test_both_authorities_success_resolves(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = gh_success()
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A,)


def test_missing_github_check_runs_stays_unresolved(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = gh_missing()
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == ()
    assert decision.unresolved == (MERGE_A,)


def test_stale_head_sha_result_reported_as_nonterminal_stays_unresolved(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    """The GitHub Actions adapter ignores a foreign head_sha result and
    reports nonterminal (unit-tested in test_github.py); the window must
    treat that exactly like any other nonterminal read and never resolve."""

    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = CiCheck(
        outcome="nonterminal",
        reason=f"no check runs for {MERGE_A} (1 stale head_sha result(s) ignored)",
    )
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == ()
    assert decision.unresolved == (MERGE_A,)


def test_provider_error_is_journaled_once_and_item_stays_unresolved(
    multi_window: CiWindow,
    port: FakeStatusPort,
    github_port: FakeStatusPort,
    database: Database,
) -> None:
    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = GitHubError(
        "GitHub check-runs read returned status 500"
    )
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == ()
    assert decision.unresolved == (MERGE_A,)
    assert decision.observation_errors == (
        (MERGE_A, "github_actions", "GitHub check-runs read returned status 500"),
    )
    rows = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'ci_window.observation_failed'"
    ).fetchone()
    assert rows["n"] == 1
    item = multi_window.unresolved_items("demo")[0]
    assert item.last_observation_error == (
        "github_actions",
        "GitHub check-runs read returned status 500",
    )

    # Replay: the identical error again journals nothing new.
    second = multi_window.reconcile_at_intake("demo")
    assert second.kind == "clear"
    assert second.unresolved == (MERGE_A,)
    rows_after = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'ci_window.observation_failed'"
    ).fetchone()
    assert rows_after["n"] == 1


def test_provider_error_then_a_new_distinct_error_journals_a_second_event(
    multi_window: CiWindow,
    port: FakeStatusPort,
    github_port: FakeStatusPort,
    database: Database,
) -> None:
    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = GitHubError("boom one")
    multi_window.reconcile_at_intake("demo")
    github_port.results[MERGE_A] = GitHubError("boom two")
    multi_window.reconcile_at_intake("demo")
    rows = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'ci_window.observation_failed'"
    ).fetchone()
    assert rows["n"] == 2
    item = multi_window.unresolved_items("demo")[0]
    assert item.last_observation_error == ("github_actions", "boom two")


def test_normalize_authorities_dedupes_a_repeated_authority_preserving_order() -> (
    None
):
    """A policy that names the same authority twice must still read it
    exactly once -- and the surviving order is first-seen, not sorted."""

    assert _normalize_authorities(("circleci", "circleci"), "demo") == (
        "circleci",
    )
    assert _normalize_authorities(
        ("github_actions", "circleci", "github_actions"), "demo"
    ) == ("github_actions", "circleci")


def test_duplicated_authority_in_policy_reads_the_provider_exactly_once(
    database: Database, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    window = CiWindow(
        database=database,
        status=port,
        github_status=github_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: ("circleci", "circleci"),
    )
    window.record_merge(proven())
    port.results[MERGE_A] = success()
    decision = window.reconcile_at_intake("demo")
    assert decision.resolved == (MERGE_A,)
    assert len(port.calls) == 1


def test_both_authorities_erroring_across_two_passes_journals_two_events(
    multi_window: CiWindow,
    port: FakeStatusPort,
    github_port: FakeStatusPort,
    database: Database,
) -> None:
    """Regression: the dedup query used to look at the sha's single latest
    event regardless of provider. With two authorities both erroring every
    pass, that alternated between the two providers' events and never saw a
    repeat -- appending two NEW events every pass instead of deduplicating
    each provider's own repeated error. Scoping the dedup query to
    ``provider`` fixes this: two passes with the same two errors journal
    exactly one event per provider, two total, not four."""

    multi_window.record_merge(proven())
    port.results[MERGE_A] = CircleCiError("circleci boom")
    github_port.results[MERGE_A] = GitHubError("github boom")
    first = multi_window.reconcile_at_intake("demo")
    assert first.unresolved == (MERGE_A,)
    second = multi_window.reconcile_at_intake("demo")
    assert second.unresolved == (MERGE_A,)
    rows = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'ci_window.observation_failed'"
    ).fetchone()
    assert rows["n"] == 2


def test_rerun_after_failure_keeps_the_single_packet_with_zero_new_calls(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    multi_window.record_merge(proven())
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = gh_failure()
    first = multi_window.reconcile_at_intake("demo")
    assert first.kind == "blocked_prior_failure"
    calls_before = (list(port.calls), list(github_port.calls))
    second = multi_window.reconcile_at_intake("demo")
    assert second.kind == "blocked_prior_failure"
    assert second.packet == first.packet
    assert (list(port.calls), list(github_port.calls)) == calls_before


def test_two_unresolved_merges_with_a_github_failure_registers_one_repair(
    multi_window: CiWindow, port: FakeStatusPort, github_port: FakeStatusPort
) -> None:
    """Regression: two unresolved merges, a current GitHub Actions failure,
    exactly one failed row -- so a corrective candidate can proceed without
    marking either old merge's CI green."""

    multi_window.record_merge(proven(merge_sha=MERGE_A, pr_number=14))
    multi_window.record_merge(
        proven(
            merge_sha=MERGE_B,
            pr_number=15,
            candidate_sha="9" * 40,
            candidate_branch="feature/eng-10",
        )
    )
    port.results[MERGE_A] = success()
    github_port.results[MERGE_A] = gh_failure()
    decision = multi_window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    failed = multi_window.failed_items("demo")
    assert [item.merge_sha for item in failed] == [MERGE_A]
    unresolved = multi_window.unresolved_items("demo")
    assert [item.merge_sha for item in unresolved] == [MERGE_B]
    # MERGE_B was never queried: the failure loop stops at the first item.
    assert github_port.calls == [(REPOSITORY, "main", MERGE_A)]


# --- INFRA-333 P4: durable CircleCI history-lookup continuation ------------


def test_history_exhausted_journals_continuation_and_stays_unresolved(
    window: CiWindow, port: FakeStatusPort, database: Database
) -> None:
    """A bound exhaustion is journaled as this item's observation error
    AND its continuation, and the item stays unresolved (never blocked,
    never silently dropped)."""

    window.record_merge(proven())
    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 30, page_token="tok-1"
    )
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.unresolved == (MERGE_A,)
    assert len(decision.observation_errors) == 1
    merge_sha, provider, message = decision.observation_errors[0]
    assert (merge_sha, provider) == (MERGE_A, "circleci")
    assert "30 pages" in message
    assert window.lookup_continuation("demo", MERGE_A, "circleci", "main", MERGE_A) == (
        "tok-1",
        30,
    )
    item = window.unresolved_items("demo")[0]
    assert item.last_observation_error is not None
    assert item.last_observation_error[0] == "circleci"
    rows = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'ci_window.lookup_continuation'"
    ).fetchone()
    assert rows["n"] == 1


def test_next_attempt_resumes_from_the_stored_continuation(
    window: CiWindow, port: FakeStatusPort
) -> None:
    """The SECOND attempt must pass the stored token as ``start_page_token``
    and accumulate ``pages_fetched`` across both attempts."""

    window.record_merge(proven())
    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 30, page_token="tok-1"
    )
    window.reconcile_at_intake("demo")
    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 25, page_token="tok-2"
    )
    window.reconcile_at_intake("demo")
    assert port.start_page_tokens == [None, "tok-1"]
    assert window.lookup_continuation("demo", MERGE_A, "circleci", "main", MERGE_A) == (
        "tok-2",
        55,
    )


def test_a_match_after_exhaustion_clears_the_stored_continuation(
    window: CiWindow, port: FakeStatusPort
) -> None:
    """Once a search converges (a real match here), a stale continuation
    must never be applied to a future, unrelated attempt."""

    window.record_merge(proven())
    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 30, page_token="tok-1"
    )
    window.reconcile_at_intake("demo")
    assert window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) is not None
    port.results[MERGE_A] = success()
    decision = window.reconcile_at_intake("demo")
    assert decision.resolved == (MERGE_A,)
    assert port.start_page_tokens[-1] == "tok-1"
    assert (
        window.lookup_continuation("demo", MERGE_A, "circleci", "main", MERGE_A)
        is None
    )


def test_lookup_ceiling_reached_refuses_with_a_distinct_message_but_keeps_progress(
    database: Database,
) -> None:
    """Once the CUMULATIVE page ceiling is reached, the observation error
    names the ceiling explicitly (a distinct, operator-actionable message)
    -- but the continuation this attempt found is still recorded, so
    raising ``ci_lookup_max_pages`` resumes forward, never replays pages
    already proven empty."""

    port = FakeStatusPort()
    bounded_window = CiWindow(
        database=database,
        status=port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_lookup_max_pages=40,
    )
    bounded_window.record_merge(proven())
    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 30, page_token="tok-a"
    )
    first = bounded_window.reconcile_at_intake("demo")
    assert "ceiling" not in first.observation_errors[0][2]

    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 15, page_token="tok-b"
    )
    second = bounded_window.reconcile_at_intake("demo")
    _, _, message = second.observation_errors[0]
    assert "ci_lookup_max_pages" in message
    assert "45" in message
    assert bounded_window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("tok-b", 45)


# --- INFRA-384 correction 804a4112 packet 5: late CircleCI reads -----------


def test_a_late_circleci_authority_exhausted_past_ceiling_stops_re_reading(
    database: Database,
) -> None:
    """``read_late_failures`` must route a still-pending CircleCI
    authority through the SAME continuation/ceiling/observation-failure
    helpers as the main reconcile -- never a separate unbounded read.

    GitHub Actions fails first (terminal), leaving CircleCI pending on
    the stored failure. Each subsequent late read that exhausts
    CircleCI's page bound records the existing observation-failure
    diagnostic and resumes from its own stored continuation; once the
    cumulative ceiling is reached, a further late read makes ZERO more
    provider calls -- it never re-reads from page 1 forever."""

    port = FakeStatusPort()
    github_port = FakeStatusPort()
    bounded_window = CiWindow(
        database=database,
        status=port,
        github_status=github_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: ("circleci", "github_actions"),
        ci_lookup_max_pages=40,
    )
    bounded_window.record_merge(proven())
    port.results[MERGE_A] = running()
    github_port.results[MERGE_A] = gh_failure()
    decision = bounded_window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"

    [item] = bounded_window.late_failure_candidates("demo")
    assert item.merge_sha == MERGE_A

    # First late read: exhausted well short of the ceiling. The exact
    # continuation is journaled and the diagnostic names no ceiling yet.
    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 30, page_token="tok-a"
    )
    first = bounded_window.read_late_failures("demo", item)
    assert first is not None and first.checks == ()
    assert bounded_window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("tok-a", 30)
    first_error = bounded_window.last_observation_error("demo", MERGE_A)
    assert first_error is not None and first_error[0] == "circleci"
    assert "ceiling" not in first_error[1]
    assert port.start_page_tokens[-1] is None

    # Second late read resumes from the stored token and crosses the
    # cumulative ceiling (30 + 15 = 45 >= 40): the diagnostic now names
    # the ceiling explicitly, but the fresh continuation is still kept.
    port.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 15, page_token="tok-b"
    )
    second = bounded_window.read_late_failures("demo", item)
    assert second is not None and second.checks == ()
    assert port.start_page_tokens[-1] == "tok-a"
    assert bounded_window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("tok-b", 45)
    second_error = bounded_window.last_observation_error("demo", MERGE_A)
    assert second_error is not None
    assert "ci_lookup_max_pages" in second_error[1]
    assert "45" in second_error[1]

    # Third late read: the ceiling is already fully spent, so this makes
    # ZERO further CircleCI calls -- never a fresh page-1 read -- and the
    # stored continuation is left exactly as it was.
    calls_before = len(port.calls)
    third = bounded_window.read_late_failures("demo", item)
    assert third is not None and third.checks == ()
    assert len(port.calls) == calls_before
    third_error = bounded_window.last_observation_error("demo", MERGE_A)
    assert third_error is not None and "ci_lookup_max_pages" in third_error[1]
    assert bounded_window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("tok-b", 45)


def test_a_late_circleci_authority_reads_no_provider_error(
    database: Database,
) -> None:
    """A non-exhaustion CircleCI/GitHub read error is journaled as an
    observation failure too -- never silently swallowed -- and the
    authority stays pending."""

    port = FakeStatusPort()
    github_port = FakeStatusPort()
    bounded_window = CiWindow(
        database=database,
        status=port,
        github_status=github_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: ("circleci", "github_actions"),
    )
    bounded_window.record_merge(proven())
    port.results[MERGE_A] = running()
    github_port.results[MERGE_A] = gh_failure()
    assert bounded_window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    [item] = bounded_window.late_failure_candidates("demo")

    port.results[MERGE_A] = CircleCiError("transient CircleCI 500")
    read = bounded_window.read_late_failures("demo", item)
    assert read is not None and read.checks == ()
    error = bounded_window.last_observation_error("demo", MERGE_A)
    assert error == ("circleci", "transient CircleCI 500")
    # The authority is still pending: the same item is still a candidate.
    [still_pending] = bounded_window.late_failure_candidates("demo")
    assert still_pending.merge_sha == MERGE_A


# --- INFRA-333 P5: observation/continuation identity is project-scoped -----


def test_two_projects_sharing_a_merge_sha_report_only_their_own_error(
    database: Database,
) -> None:
    """Regression: dedup/retrieval used to be scoped by merge_sha (+
    provider for dedup) alone, so two projects recording a ledger row for
    the SAME merge sha could see each other's observation error."""

    port_a = FakeStatusPort()
    port_b = FakeStatusPort()
    window_a = CiWindow(
        database=database, status=port_a, max_unresolved=2, now=lambda: NOW
    )
    window_b = CiWindow(
        database=database, status=port_b, max_unresolved=2, now=lambda: NOW
    )
    window_a.record_merge(proven())
    window_b.record_merge(
        replace(proven(), project_key="other", pr_number=99)
    )
    port_a.results[MERGE_A] = CircleCiError("project A boom")
    port_b.results[MERGE_A] = CircleCiError("project B boom")
    window_a.reconcile_at_intake("demo")
    window_b.reconcile_at_intake("other")

    item_a = window_a.unresolved_items("demo")[0]
    item_b = window_b.unresolved_items("other")[0]
    assert item_a.last_observation_error == ("circleci", "project A boom")
    assert item_b.last_observation_error == ("circleci", "project B boom")

    # Alternating repeats stay deduplicated PER PROJECT -- never appending
    # a needless event because the other project's row looked "latest".
    window_a.reconcile_at_intake("demo")
    window_b.reconcile_at_intake("other")
    rows = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'ci_window.observation_failed'"
    ).fetchone()
    assert rows["n"] == 2
    assert window_a.unresolved_items("demo")[0].last_observation_error == (
        "circleci",
        "project A boom",
    )
    assert window_b.unresolved_items("other")[0].last_observation_error == (
        "circleci",
        "project B boom",
    )


def test_two_projects_sharing_a_merge_sha_do_not_share_a_continuation(
    database: Database,
) -> None:
    """The SAME P5 scoping applies to the P4 continuation identity: two
    projects' lookups for the same merge sha must never cross-apply."""

    port_a = FakeStatusPort()
    port_b = FakeStatusPort()
    window_a = CiWindow(
        database=database, status=port_a, max_unresolved=2, now=lambda: NOW
    )
    window_b = CiWindow(
        database=database, status=port_b, max_unresolved=2, now=lambda: NOW
    )
    window_a.record_merge(proven())
    window_b.record_merge(replace(proven(), project_key="other", pr_number=99))
    port_a.results[MERGE_A] = CircleCiHistoryExhausted(
        SLUG, "main", MERGE_A, 30, page_token="tok-a"
    )
    window_a.reconcile_at_intake("demo")

    assert window_a.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("tok-a", 30)
    assert (
        window_b.lookup_continuation("other", MERGE_A, "circleci", "main", MERGE_A)
        is None
    )
    # Project B's own attempt never inherits project A's stored token.
    port_b.results[MERGE_A] = success()
    window_b.reconcile_at_intake("other")
    assert port_b.start_page_tokens == [None]


# --- End-to-end wiring proof: real adapters, scripted HTTP transports ------

_GHA_SHA = MERGE_A
_GHA_PATH = f"/repos/{REPOSITORY}/commits/{_GHA_SHA}/check-runs"
_CC_SLUG = SLUG
_CC_PIPELINE_PATH = f"/project/{_CC_SLUG}/pipeline"
_CC_PIPELINE_ID = "11111111-2222-3333-4444-555555555555"
_CC_WORKFLOW_PATH = f"/pipeline/{_CC_PIPELINE_ID}/workflow"
_CC_WORKFLOW_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


@dataclass
class _FakeHttpTransport:
    """A minimal recording transport shared in shape by both fake clients.

    Both ``CircleCiTransport`` and ``GitHubTransport`` are narrow
    ``Protocol``s with the same ``request(method, path, *, query=...)``
    shape (GitHub's also accepts ``body``); one double serves either by
    returning whichever response type was queued for that path.

    ``calls`` records every request made (INFRA-333 P2), so a test can
    assert an EXACT request count -- in particular, that a reconciliation
    once the cumulative page ceiling is spent makes ZERO further calls.
    """

    responses: dict[tuple[str, str], list[Any]] = field(default_factory=dict)
    calls: list[tuple[str, str, Any, Any]] = field(default_factory=list)

    def queue(self, method: str, path: str, response: Any) -> None:
        self.responses.setdefault((method, path), []).append(response)

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> Any:
        self.calls.append((method, path, query, body))
        queued = self.responses.get((method, path))
        if not queued:
            raise AssertionError(f"unexpected call {method} {path}")
        return queued.pop(0)


def test_end_to_end_wiring_through_real_adapters_and_scripted_transports(
    database: Database,
) -> None:
    """Full-stack proof: real CircleCiStatusAdapter and
    GitHubActionsStatusAdapter, each behind its own scripted HTTP
    transport, driven entirely through ``CiWindow.reconcile_at_intake``."""

    cc_transport = _FakeHttpTransport()
    cc_transport.queue(
        "GET",
        _CC_PIPELINE_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_PIPELINE_ID,
                        "number": 42,
                        "state": "created",
                        "created_at": "2026-08-28T00:00:00Z",
                        "vcs": {"revision": MERGE_A, "branch": "main"},
                    }
                ],
                "next_page_token": None,
            },
        ),
    )
    cc_transport.queue(
        "GET",
        _CC_WORKFLOW_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_WORKFLOW_ID,
                        "name": "build-test",
                        "status": "success",
                        "pipeline_id": _CC_PIPELINE_ID,
                    }
                ],
                "next_page_token": None,
            },
        ),
    )
    circleci_adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=cc_transport, max_pages=3)
    )

    gha_transport = _FakeHttpTransport()
    gha_transport.queue(
        "GET",
        _GHA_PATH,
        GitHubResponse(
            200,
            {
                "total_count": 1,
                "check_runs": [
                    {
                        "id": 7,
                        "name": "Lint",
                        "status": "completed",
                        "conclusion": "failure",
                        "html_url": "https://github.com/j-paterson/demo/actions/runs/7",
                        "head_sha": _GHA_SHA,
                        "check_suite": {"id": 900},
                        "app": {"id": 15368, "slug": "github-actions"},
                    }
                ],
            },
        ),
    )
    github_adapter = GitHubActionsStatusAdapter(
        GitHubActionsClient(transport=gha_transport)
    )

    window = CiWindow(
        database=database,
        status=circleci_adapter,
        github_status=github_adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: ("circleci", "github_actions"),
    )
    window.record_merge(proven())
    decision = window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    packet = decision.packet
    assert packet is not None
    assert "GitHub Actions" in packet.evidence
    assert "Lint" in packet.evidence
    assert "7" in packet.evidence


# --- INFRA-509: per-project non-blocking CI workflows ----------------------

_MC_WORKFLOW_ID = "cccccccc-cccc-cccc-cccc-cccccccccccc"
_MC_WORKFLOW_NAME = "Preview Deployment (Mission Control)"
_CC_JOB_PATH = f"/workflow/{_CC_WORKFLOW_ID}/job"


def test_non_blocking_workflow_failure_settles_with_no_correction(
    database: Database,
) -> None:
    """INFRA-509: a pipeline whose ONLY failure is in a workflow the
    project has declared non-blocking (``ci_non_blocking_workflows``)
    settles the merge ledger 'resolved' through the real production
    entry point (``CiWindow.reconcile_at_intake``) -- no correction
    packet, no held window."""

    transport = _FakeHttpTransport()
    transport.queue(
        "GET",
        _CC_PIPELINE_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_PIPELINE_ID,
                        "number": 42,
                        "state": "created",
                        "created_at": "2026-08-28T00:00:00Z",
                        "vcs": {"revision": MERGE_A, "branch": "main"},
                    }
                ],
                "next_page_token": None,
            },
        ),
    )
    transport.queue(
        "GET",
        _CC_WORKFLOW_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_WORKFLOW_ID,
                        "name": "build-test",
                        "status": "success",
                        "pipeline_id": _CC_PIPELINE_ID,
                    },
                    {
                        "id": _MC_WORKFLOW_ID,
                        "name": _MC_WORKFLOW_NAME,
                        "status": "failed",
                        "pipeline_id": _CC_PIPELINE_ID,
                    },
                ],
                "next_page_token": None,
            },
        ),
    )
    adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=transport, max_pages=3),
        # INFRA-509 critique F2: the adapter resolves non-blocking names
        # itself, keyed by the EXACT project_slug it receives -- the
        # window threads nothing.
        non_blocking_workflows=lambda slug: (
            frozenset({_MC_WORKFLOW_NAME}) if slug == _CC_SLUG else frozenset()
        ),
    )
    window = CiWindow(
        database=database,
        status=adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: "circleci",
    )
    window.record_merge(proven())

    decision = window.reconcile_at_intake("demo")

    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A,)
    assert window.stored_failure("demo") is None
    row = database.execute(
        "SELECT state, reason FROM ci_merge_ledger WHERE merge_sha = ?",
        (MERGE_A,),
    ).fetchone()
    assert row["state"] == "resolved"
    assert "non-blocking workflow" in str(row["reason"])
    # A workflow excluded from the failure classification purely by name
    # never needs its job list fetched at all.
    assert (
        "GET",
        _CC_JOB_PATH,
        None,
        None,
    ) not in transport.calls


def test_unlisted_workflow_failure_still_opens_a_correction(
    database: Database,
) -> None:
    """The same project, with the SAME non-blocking declaration, still
    fails closed on a failure in a workflow that declaration does not
    name -- the allowlist is narrow, never a general suppression."""

    transport = _FakeHttpTransport()
    transport.queue(
        "GET",
        _CC_PIPELINE_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_PIPELINE_ID,
                        "number": 42,
                        "state": "created",
                        "created_at": "2026-08-28T00:00:00Z",
                        "vcs": {"revision": MERGE_A, "branch": "main"},
                    }
                ],
                "next_page_token": None,
            },
        ),
    )
    transport.queue(
        "GET",
        _CC_WORKFLOW_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_WORKFLOW_ID,
                        "name": "build-test",
                        "status": "failed",
                        "pipeline_id": _CC_PIPELINE_ID,
                    }
                ],
                "next_page_token": None,
            },
        ),
    )
    transport.queue(
        "GET",
        _CC_JOB_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {"name": "pytest", "status": "failed", "job_number": 7}
                ],
                "next_page_token": None,
            },
        ),
    )
    adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=transport, max_pages=3),
        # Declares Mission Control non-blocking -- NOT "build-test", the
        # workflow that actually failed here.
        non_blocking_workflows=lambda slug: (
            frozenset({_MC_WORKFLOW_NAME}) if slug == _CC_SLUG else frozenset()
        ),
    )
    window = CiWindow(
        database=database,
        status=adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: "circleci",
    )
    window.record_merge(proven())

    decision = window.reconcile_at_intake("demo")

    assert decision.kind == "blocked_prior_failure"
    packet = decision.packet
    assert packet is not None
    assert "build-test" in packet.evidence
    row = database.execute(
        "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?", (MERGE_A,)
    ).fetchone()
    assert row["state"] == "failed"


def test_non_blocking_workflow_canceled_after_a_failed_job_still_settles(
    database: Database,
) -> None:
    """INFRA-509 critique F1: CircleCI auto-cancels the previous merge's
    preview workflow when the next merge lands (INFRA-446), which can
    leave a listed non-blocking workflow CANCELED behind an already-
    failed job. That job-level evidence must never resurrect a failure
    for a workflow the project has declared non-blocking by name -- no
    job evidence is read for it at all."""

    transport = _FakeHttpTransport()
    transport.queue(
        "GET",
        _CC_PIPELINE_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_PIPELINE_ID,
                        "number": 42,
                        "state": "created",
                        "created_at": "2026-08-28T00:00:00Z",
                        "vcs": {"revision": MERGE_A, "branch": "main"},
                    }
                ],
                "next_page_token": None,
            },
        ),
    )
    transport.queue(
        "GET",
        _CC_WORKFLOW_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_WORKFLOW_ID,
                        "name": "build-test",
                        "status": "success",
                        "pipeline_id": _CC_PIPELINE_ID,
                    },
                    {
                        "id": _MC_WORKFLOW_ID,
                        "name": _MC_WORKFLOW_NAME,
                        "status": "canceled",
                        "pipeline_id": _CC_PIPELINE_ID,
                    },
                ],
                "next_page_token": None,
            },
        ),
    )
    # No job-list response is queued for the Mission Control workflow at
    # all: if the code fetched it, the FakeTransport would raise on the
    # unqueued call, failing the test loudly.
    adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=transport, max_pages=3),
        non_blocking_workflows=lambda slug: (
            frozenset({_MC_WORKFLOW_NAME}) if slug == _CC_SLUG else frozenset()
        ),
    )
    window = CiWindow(
        database=database,
        status=adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: "circleci",
    )
    window.record_merge(proven())

    decision = window.reconcile_at_intake("demo")

    assert decision.kind == "clear"
    assert decision.resolved == (MERGE_A,)
    assert window.stored_failure("demo") is None


# --- INFRA-333 P2: cumulative lookup-page ceiling enforced up front --------


def _queue_non_matching_pipeline_pages(
    transport: _FakeHttpTransport, *, start: int, count: int
) -> None:
    """Queue ``count`` pipeline-list pages, none matching any revision,
    each pointing at the next sequential token (``p{start}``..)."""

    for offset in range(count):
        index = start + offset
        transport.queue(
            "GET",
            _CC_PIPELINE_PATH,
            CircleCiResponse(
                200, {"items": [], "next_page_token": f"p{index + 1}"}
            ),
        )


def _matching_pipeline_and_workflow_response(transport: _FakeHttpTransport) -> None:
    """Queue one pipeline-list page containing the exact-revision match,
    plus its (single, successful) workflow page."""

    transport.queue(
        "GET",
        _CC_PIPELINE_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_PIPELINE_ID,
                        "number": 42,
                        "state": "created",
                        "created_at": "2026-08-28T00:00:00Z",
                        "vcs": {"revision": MERGE_A, "branch": "main"},
                    }
                ],
                "next_page_token": None,
            },
        ),
    )
    transport.queue(
        "GET",
        _CC_WORKFLOW_PATH,
        CircleCiResponse(
            200,
            {
                "items": [
                    {
                        "id": _CC_WORKFLOW_ID,
                        "name": "build-test",
                        "status": "success",
                        "pipeline_id": _CC_PIPELINE_ID,
                    }
                ],
                "next_page_token": None,
            },
        ),
    )


def test_ceiling_smaller_than_client_bound_limits_the_very_first_attempt(
    database: Database,
) -> None:
    """A ``ci_lookup_max_pages`` ceiling of 5, smaller than the real
    client's own configured per-attempt bound of 30, must cap the FIRST
    ever attempt (no stored continuation yet) at exactly 5 pages -- the
    budget is enforced before AND during the walk, not only once a
    stored continuation exists."""

    transport = _FakeHttpTransport()
    _queue_non_matching_pipeline_pages(transport, start=1, count=5)
    adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=transport, max_pages=30)
    )
    window = CiWindow(
        database=database,
        status=adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_lookup_max_pages=5,
    )
    window.record_merge(proven())

    decision = window.reconcile_at_intake("demo")

    assert decision.unresolved == (MERGE_A,)
    pipeline_calls = [c for c in transport.calls if c[1] == _CC_PIPELINE_PATH]
    assert len(pipeline_calls) == 5
    assert window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("p6", 5)


def test_lookup_ceiling_enforced_before_the_call_zero_calls_once_spent(
    database: Database,
) -> None:
    """INFRA-333 P2: a ceiling of 40 fetches exactly 30 pages on the
    first attempt, then exactly the remaining 10 on the second -- and
    once the FULL cumulative budget is spent, a third reconciliation
    makes ZERO further provider calls and leaves the continuation
    exactly as the second attempt left it."""

    transport = _FakeHttpTransport()
    _queue_non_matching_pipeline_pages(transport, start=1, count=40)
    adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=transport, max_pages=30)
    )
    window = CiWindow(
        database=database,
        status=adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_lookup_max_pages=40,
    )
    window.record_merge(proven())

    first = window.reconcile_at_intake("demo")
    assert first.unresolved == (MERGE_A,)
    assert (
        len([c for c in transport.calls if c[1] == _CC_PIPELINE_PATH]) == 30
    )
    assert "ceiling" not in first.observation_errors[0][2]
    assert window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("p31", 30)

    second = window.reconcile_at_intake("demo")
    assert (
        len([c for c in transport.calls if c[1] == _CC_PIPELINE_PATH]) == 40
    )
    _, _, second_message = second.observation_errors[0]
    assert "ci_lookup_max_pages" in second_message
    assert "40" in second_message
    assert window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("p41", 40)

    calls_before_third = len(transport.calls)
    third = window.reconcile_at_intake("demo")
    assert len(transport.calls) == calls_before_third
    _, _, third_message = third.observation_errors[0]
    assert "ceiling" in third_message
    assert "p41" in third_message
    assert window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("p41", 40)


def test_raising_the_ceiling_resumes_the_stored_continuation_without_replay(
    database: Database,
) -> None:
    """Once an operator raises ``ci_lookup_max_pages``, a NEW window
    constructed over the SAME database resumes exactly from the stored
    continuation and classifies a revision found on the very next page
    -- never replaying the pages the first window already exhausted."""

    first_transport = _FakeHttpTransport()
    _queue_non_matching_pipeline_pages(first_transport, start=1, count=5)
    first_adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=first_transport, max_pages=30)
    )
    first_window = CiWindow(
        database=database,
        status=first_adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_lookup_max_pages=5,
    )
    first_window.record_merge(proven())
    first_decision = first_window.reconcile_at_intake("demo")
    assert first_decision.unresolved == (MERGE_A,)
    assert first_window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) == ("p6", 5)

    second_transport = _FakeHttpTransport()
    _matching_pipeline_and_workflow_response(second_transport)
    second_adapter = CircleCiStatusAdapter(
        CircleCiClient(transport=second_transport, max_pages=30)
    )
    second_window = CiWindow(
        database=database,
        status=second_adapter,
        max_unresolved=2,
        now=lambda: NOW,
        ci_lookup_max_pages=50,
    )

    second_decision = second_window.reconcile_at_intake("demo")

    assert second_decision.resolved == (MERGE_A,)
    pipeline_calls = [
        c for c in second_transport.calls if c[1] == _CC_PIPELINE_PATH
    ]
    assert len(pipeline_calls) == 1
    assert pipeline_calls[0][2] == {"branch": "main", "page-token": "p6"}
    assert second_window.lookup_continuation(
        "demo", MERGE_A, "circleci", "main", MERGE_A
    ) is None


# --- INFRA-333 P3: guarded continuation mutation + compare-and-set --------


@dataclass
class InterleavingExhaustionPort:
    """Port whose check suspends the caller (to let another owner act)
    and then raises a scripted ``CircleCiHistoryExhausted`` -- unlike
    ``InterleavingPort`` above, which only ever returns a classified
    ``CiCheck``."""

    exhausted: CircleCiHistoryExhausted
    before_return: Any
    calls: int = 0

    def check(
        self,
        project_slug: str,
        branch: str,
        merge_sha: str,
        *,
        start_page_token: str | None = None,
    ) -> CiCheck:
        self.calls += 1
        self.before_return()
        raise self.exhausted


def test_expired_owner_resuming_after_a_recovery_never_appends_a_stale_continuation(
    tmp_path: Path,
) -> None:
    """INFRA-333 P3: owner A's lease expires while its CircleCI read is in
    flight; owner B recovers the event's claim, reconciles, and persists
    its OWN continuation. When A's suspended read finally returns (an
    exhaustion, from A's now-stale attempt), A's write must be refused --
    it no longer owns the claim -- so the winning (B's) token stays the
    latest continuation, with no stale event ever appended."""

    clock = Clock(NOW)
    db_path = tmp_path / "state.db"
    db_stale = Database.open(db_path)
    db_current = Database.open(db_path)
    try:
        port_current = FakeStatusPort()
        port_current.results[MERGE_A] = CircleCiHistoryExhausted(
            SLUG, "main", MERGE_A, 12, page_token="tok-winner"
        )
        window_current = CiWindow(
            database=db_current,
            status=port_current,
            max_unresolved=2,
            now=clock.now,
        )
        outcome: dict[str, Any] = {}

        def while_stale_is_suspended() -> None:
            clock.advance(301)
            outcome["current"] = window_current.reconcile_event(
                "demo", "evt-9", IDENTITY
            )

        port_stale = InterleavingExhaustionPort(
            CircleCiHistoryExhausted(
                SLUG, "main", MERGE_A, 9, page_token="tok-stale"
            ),
            while_stale_is_suspended,
        )
        window_stale = CiWindow(
            database=db_stale, status=port_stale, max_unresolved=2, now=clock.now
        )
        window_stale.record_merge(proven())

        decision_stale = window_stale.reconcile_event("demo", "evt-9", IDENTITY)

        assert outcome["current"].kind == "clear"
        assert outcome["current"].unresolved == (MERGE_A,)
        assert decision_stale.kind == "clear"
        assert decision_stale.unresolved == (MERGE_A,)

        rows = db_stale.execute(
            "SELECT COUNT(*) AS n FROM events "
            "WHERE event_type = 'ci_window.lookup_continuation'"
        ).fetchone()
        assert rows["n"] == 1
        assert window_stale.lookup_continuation(
            "demo", MERGE_A, "circleci", "main", MERGE_A
        ) == ("tok-winner", 12)
    finally:
        db_stale.close()
        db_current.close()


def test_racing_continuation_writers_from_the_same_prior_exactly_one_wins(
    tmp_path: Path,
) -> None:
    """INFRA-333 P3: two UNGUARDED reconciliations (``reconcile_at_intake``,
    no event claim at all) both read the SAME prior continuation and race
    to persist the next one. Exactly one mutation must win the
    compare-and-set; the loser must perform no durable overwrite."""

    db_path = tmp_path / "state.db"
    db_seed = Database.open(db_path)
    db_x = Database.open(db_path)
    db_y = Database.open(db_path)
    try:
        seed_port = FakeStatusPort()
        seed_port.results[MERGE_A] = CircleCiHistoryExhausted(
            SLUG, "main", MERGE_A, 10, page_token="tok-0"
        )
        window_seed = CiWindow(
            database=db_seed, status=seed_port, max_unresolved=2, now=lambda: NOW
        )
        window_seed.record_merge(proven())
        window_seed.reconcile_at_intake("demo")
        assert window_seed.lookup_continuation(
            "demo", MERGE_A, "circleci", "main", MERGE_A
        ) == ("tok-0", 10)

        port_y = FakeStatusPort()
        port_y.results[MERGE_A] = CircleCiHistoryExhausted(
            SLUG, "main", MERGE_A, 7, page_token="tok-y"
        )
        window_y = CiWindow(
            database=db_y, status=port_y, max_unresolved=2, now=lambda: NOW
        )

        def while_x_is_suspended() -> None:
            window_y.reconcile_at_intake("demo")

        port_x = InterleavingExhaustionPort(
            CircleCiHistoryExhausted(
                SLUG, "main", MERGE_A, 5, page_token="tok-x"
            ),
            while_x_is_suspended,
        )
        window_x = CiWindow(
            database=db_x, status=port_x, max_unresolved=2, now=lambda: NOW
        )

        decision_x = window_x.reconcile_at_intake("demo")

        assert decision_x.kind == "clear"
        assert decision_x.unresolved == (MERGE_A,)
        rows = db_seed.execute(
            "SELECT COUNT(*) AS n FROM events "
            "WHERE event_type = 'ci_window.lookup_continuation'"
        ).fetchone()
        # The seed write, plus exactly ONE winner from the race -- the
        # loser (x) durably overwrote nothing.
        assert rows["n"] == 2
        assert window_x.lookup_continuation(
            "demo", MERGE_A, "circleci", "main", MERGE_A
        ) == ("tok-y", 17)
    finally:
        db_seed.close()
        db_x.close()
        db_y.close()


def test_continuing_from_the_winning_token_to_failure_replay_is_idempotent(
    tmp_path: Path,
) -> None:
    """Once a reconciliation continues from a durably-won continuation
    token to a terminal failure, a REPLAY must never duplicate the
    ledger transition -- the failure is read straight from committed
    state, with zero further provider calls."""

    db_path = tmp_path / "state.db"
    db_winner = Database.open(db_path)
    db_continue = Database.open(db_path)
    try:
        winner_port = FakeStatusPort()
        winner_port.results[MERGE_A] = CircleCiHistoryExhausted(
            SLUG, "main", MERGE_A, 17, page_token="tok-y"
        )
        window_winner = CiWindow(
            database=db_winner,
            status=winner_port,
            max_unresolved=2,
            now=lambda: NOW,
        )
        window_winner.record_merge(proven())
        window_winner.reconcile_at_intake("demo")
        assert window_winner.lookup_continuation(
            "demo", MERGE_A, "circleci", "main", MERGE_A
        ) == ("tok-y", 17)

        continuing_port = FakeStatusPort()
        continuing_port.results[MERGE_A] = failed()
        window_continue = CiWindow(
            database=db_continue,
            status=continuing_port,
            max_unresolved=2,
            now=lambda: NOW,
        )

        first = window_continue.reconcile_at_intake("demo")
        assert first.kind == "blocked_prior_failure"
        assert continuing_port.start_page_tokens == ["tok-y"]
        assert window_continue.lookup_continuation(
            "demo", MERGE_A, "circleci", "main", MERGE_A
        ) is None
        failed_rows = db_continue.execute(
            "SELECT COUNT(*) AS n FROM ci_merge_ledger "
            "WHERE project_key = 'demo' AND merge_sha = ? AND state = 'failed'",
            (MERGE_A,),
        ).fetchone()
        assert failed_rows["n"] == 1

        replay = window_continue.reconcile_at_intake("demo")

        assert replay.kind == "blocked_prior_failure"
        assert replay.packet == first.packet
        # The item is no longer unresolved: the CI port is never
        # consulted again for it.
        assert continuing_port.start_page_tokens == ["tok-y"]
        failed_rows_after = db_continue.execute(
            "SELECT COUNT(*) AS n FROM ci_merge_ledger "
            "WHERE project_key = 'demo' AND merge_sha = ? AND state = 'failed'",
            (MERGE_A,),
        ).fetchone()
        assert failed_rows_after["n"] == 1
    finally:
        db_winner.close()
        db_continue.close()


def test_independent_github_failure_dominates_when_circleci_loses_its_clear_cas(
    tmp_path: Path,
) -> None:
    """INFRA-333 correction 074bd1e4, required test (3): a refused
    CircleCI continuation clear discards ONLY the circleci authority's
    observation for this pass -- an independent GitHub Actions terminal
    failure, evaluated in the SAME pass, still fails the item on its own
    exact result."""

    db_path = tmp_path / "state.db"
    db_seed = Database.open(db_path)
    db_x = Database.open(db_path)
    db_y = Database.open(db_path)
    try:
        # Seed: circleci's history search exhausts once, storing
        # continuation tok-0/10 for this item.
        seed_circleci = FakeStatusPort()
        seed_circleci.results[MERGE_A] = CircleCiHistoryExhausted(
            SLUG, "main", MERGE_A, 10, page_token="tok-0"
        )
        seed_github = FakeStatusPort()
        seed_github.results[MERGE_A] = gh_missing()
        window_seed = CiWindow(
            database=db_seed,
            status=seed_circleci,
            github_status=seed_github,
            max_unresolved=2,
            now=lambda: NOW,
            ci_policy=lambda _: ("circleci", "github_actions"),
        )
        window_seed.record_merge(proven())
        seed_decision = window_seed.reconcile_at_intake("demo")
        assert seed_decision.kind == "clear"
        assert window_seed.lookup_continuation(
            "demo", MERGE_A, "circleci", "main", MERGE_A
        ) == ("tok-0", 10)

        # Worker Y races ahead, independently of X, and clears circleci's
        # continuation after its own search converges as nonterminal.
        y_circleci = FakeStatusPort()
        y_circleci.results[MERGE_A] = running()
        y_github = FakeStatusPort()
        y_github.results[MERGE_A] = gh_missing()
        window_y = CiWindow(
            database=db_y,
            status=y_circleci,
            github_status=y_github,
            max_unresolved=2,
            now=lambda: NOW,
            ci_policy=lambda _: ("circleci", "github_actions"),
        )

        def while_x_is_suspended() -> None:
            decision_y = window_y.reconcile_at_intake("demo")
            assert decision_y.kind == "clear"

        # X's circleci search CONVERGES this time -- a terminal CircleCI
        # failure, not another exhaustion -- from its stale tok-0 view,
        # attempting a CLEAR that must lose the CAS against Y's advance.
        # X's github_actions authority independently returns its OWN
        # terminal failure in the SAME pass.
        x_circleci = InterleavingPort(
            result=failed(),
            before_return=while_x_is_suspended,
        )
        x_github = FakeStatusPort()
        x_github.results[MERGE_A] = gh_failure()
        window_x = CiWindow(
            database=db_x,
            status=x_circleci,
            github_status=x_github,
            max_unresolved=2,
            now=lambda: NOW,
            ci_policy=lambda _: ("circleci", "github_actions"),
        )

        decision_x = window_x.reconcile_at_intake("demo")

        assert decision_x.kind == "blocked_prior_failure"
        packet = decision_x.packet
        assert packet is not None
        # GitHub Actions' OWN independent failure fails the item -- never
        # the discarded, stale-view CircleCI failure (whose evidence
        # would mention "build-test"/"pytest").
        assert "GitHub Actions" in packet.evidence
        assert "Lint" in packet.evidence
        assert "build-test" not in packet.evidence
        assert "pytest" not in packet.evidence
        # Y's winning clear is untouched by X's discarded observation.
        assert window_x.lookup_continuation(
            "demo", MERGE_A, "circleci", "main", MERGE_A
        ) is None
    finally:
        db_seed.close()
        db_x.close()
        db_y.close()


# --- INFRA-446: the cancelled-failure re-classification's read-only half --


def cancelled() -> CiCheck:
    """The exact shape the live pr2-reboot rows recorded: a workflow whose
    terminal status is CANCELED, named at the end of the reason."""

    return CiCheck(
        outcome="failure",
        reason="workflow Preview Deployment (Platform) canceled",
        evidence=("job Update Platform Preview Deployment (294181) canceled",),
    )


def _fail_item(window: CiWindow, port: FakeStatusPort, check: CiCheck) -> None:
    window.record_merge(proven())
    port.results[MERGE_A] = check
    window.reconcile_at_intake("demo")
    assert [item.merge_sha for item in window.failed_items("demo")] == [MERGE_A]


def test_stopped_failed_items_selects_only_cancelled_shaped_reasons(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    _fail_item(window, port, cancelled())
    window.record_merge(proven(merge_sha=MERGE_B, pr_number=15))

    # The still-unresolved item is not a candidate; the cancelled failed
    # row is.
    assert [i.merge_sha for i in window.stopped_failed_items("demo")] == [MERGE_A]

    # An ordinary failure is never a candidate, however it is worded.
    database.execute(
        "UPDATE ci_merge_ledger SET reason = 'workflow build-test failed' "
        "WHERE merge_sha = ?",
        (MERGE_A,),
    )
    assert window.stopped_failed_items("demo") == ()


@pytest.mark.parametrize(
    ("merge_sha", "expected_code"),
    [("9" * 40, "no_ledger_row"), (MERGE_B, "not_failed")],
)
def test_recheck_refuses_a_row_it_cannot_reclassify(
    port: FakeStatusPort, window: CiWindow, merge_sha: str, expected_code: str
) -> None:
    _fail_item(window, port, cancelled())
    window.record_merge(proven(merge_sha=MERGE_B, pr_number=15))
    calls_before = len(port.calls)

    with pytest.raises(StoppedFailureRefused) as refusal:
        window.recheck_stopped_failure("demo", merge_sha)

    assert refusal.value.code == expected_code
    # No provider was asked anything: every precondition is local.
    assert port.calls[calls_before:] == []


def test_recheck_refuses_a_failure_that_never_named_a_cancellation(
    port: FakeStatusPort, window: CiWindow
) -> None:
    _fail_item(window, port, failed())
    calls_before = len(port.calls)

    with pytest.raises(StoppedFailureRefused) as refusal:
        window.recheck_stopped_failure("demo", MERGE_A)

    assert refusal.value.code == "reason_not_cancelled"
    assert port.calls[calls_before:] == []


def test_recheck_surfaces_an_observation_error_rather_than_deciding(
    port: FakeStatusPort, window: CiWindow
) -> None:
    _fail_item(window, port, cancelled())
    port.results[MERGE_A] = CircleCiError("CircleCI pipeline returned status 500")

    with pytest.raises(StoppedFailureRefused) as refusal:
        window.recheck_stopped_failure("demo", MERGE_A)

    assert refusal.value.code == "observation_error"
    assert window.failed_items("demo")[0].merge_sha == MERGE_A


def test_resolve_refuses_a_nonterminal_verdict_with_zero_writes(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    _fail_item(window, port, cancelled())
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    with (
        pytest.raises(StoppedFailureRefused) as refusal,
        database.transaction() as connection,
    ):
        window.resolve_stopped_failure_in(
            connection, "demo", MERGE_A, check=running()
        )

    assert refusal.value.code == "verdict_not_success"
    row = database.execute(
        "SELECT state, reason FROM ci_merge_ledger WHERE merge_sha = ?",
        (MERGE_A,),
    ).fetchone()
    assert row["state"] == "failed"
    assert row["reason"] == cancelled().reason
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before


def test_resolve_refuses_when_the_row_left_failed_under_the_cas(
    database: Database, port: FakeStatusPort, window: CiWindow
) -> None:
    """A competing successor, reviewer repair or reconciliation that moved
    the row first wins; this refuses and the caller's transaction unwinds."""

    _fail_item(window, port, cancelled())
    database.execute(
        "UPDATE ci_merge_ledger SET state = 'corrected' WHERE merge_sha = ?",
        (MERGE_A,),
    )
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    with (
        pytest.raises(StoppedFailureRefused) as refusal,
        database.transaction() as connection,
    ):
        window.resolve_stopped_failure_in(
            connection, "demo", MERGE_A, check=success()
        )

    assert refusal.value.code == "competing_mutation"
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
