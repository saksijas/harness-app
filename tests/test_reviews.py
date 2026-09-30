"""Verify ``ReviewService.record_verdict_in``'s provenance-first
attribution (INFRA-215, operator comment 295da57e).

Attribution today is inferred at review time from whatever configuration
happens to be live by then, so both package hashes land NULL whenever
nothing wires ``implementer_seat``/``merger_seat`` (today, always). Fixing
this means ``record_attribution`` (``role_packages.py``) must prefer a
PROSPECTIVELY captured ``candidate_provenance`` row over those legacy
arguments, and ``ReviewService.record_verdict_in`` must journal -- never
silently swallow -- an :class:`AttributionIncomplete` refusal while still
committing the review exactly as it does for any other attribution
failure.

Reuses ``tests.integration.test_codex_merge_acceptance.Acceptance``, the
existing local composition of the full ``ReviewService`` merge flow over a
real, migrated ``Database`` -- the same harness migration 0067's own
attribution tests there already drive through ``self.service.
complete_review`` -- rather than re-building that composition here.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.reviews
from hermes_orchestrator.ci_repair_custody import CiRepairCustody
from hermes_orchestrator.ci_window import CiWindow
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.github import MergeResult
from hermes_orchestrator.lead_assignments import resolve_originating_seat
from hermes_orchestrator.lead_outbox import (
    CorrectionPayloadError,
    LeadCorrectionOutbox,
    active_correction_reservation_in,
    prove_correction_binding,
    reserve_correction_binding_in,
)
from hermes_orchestrator.linear import LinearProjection, projection_request
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    manifest_digest_for,
    manifest_document,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge import AggregatePrCoordinator, ProvenMerge
from hermes_orchestrator.review_intake import (
    AdmittedCandidate,
    StackAdmissionBinding,
)
from hermes_orchestrator.reviews import (
    AGGREGATE_ACCEPTING,
    AGGREGATE_NON_MEMBER,
    CI_REPAIR_ESCALATION_ORIGIN_CORRECTED,
    CI_REPAIR_ESCALATION_ORIGIN_MISSING,
    CI_REPAIR_ESCALATION_ORIGIN_RESOLVED,
    CI_REPAIR_ESCALATION_ORIGIN_UNRESOLVED,
    STACK_MEMBER_FENCED,
    CiRepairEscalationRefused,
    ReviewService,
    ReworkSettlementBlocked,
    approval_projection_effect_id,
)
from hermes_orchestrator.role_packages import (
    AttributionContext,
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.verdicts import CorrectionPacket, VerdictBinding, parse_verdict
from hermes_orchestrator.work_context import work_context
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_codex_merge_acceptance import (
    BASE,
    FOURTH,
    GOOD,
    NOW,
    PROJECTS,
    REPOSITORY,
    THIRD,
    Acceptance,
    merge_sha_for,
)
from tests.test_merge import open_pull, open_summary


@pytest.fixture
def acceptance(tmp_path: Path) -> Any:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _snapshot(package_id: str) -> object:
    return resolve_snapshot(
        RolePackageSource(
            package_id=package_id,
            role="implementer",
            instructions="do the work",
            required_skills=(),
            optional_skills=(),
            goal="ship it",
            policy={},
            binding={},
        )
    )


def _events_of(acceptance: Acceptance, event_type: str) -> list[dict[str, Any]]:
    rows = acceptance.database.execute(
        "SELECT payload_json FROM events WHERE event_type = ?", (event_type,)
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


@pytest.mark.asyncio
async def test_record_verdict_prefers_a_captured_provenance_row_over_legacy_args(
    acceptance: Acceptance,
) -> None:
    """Even though ``record_verdict_in`` still passes ``implementer_seat=
    None, merger_seat=None`` (unchanged call site), a prospectively
    captured ``candidate_provenance`` row for this exact candidate wins
    outright: the recorded attribution carries ITS package hashes and
    ``attribution_source == 'provenance'``."""

    store = RolePackageStore(acceptance.database)
    implementer_snapshot = _snapshot("implementer-v1")
    merger_snapshot = _snapshot("merger-v1")
    store.bind("cell-1", 1, implementer_snapshot)
    store.bind("thr_sol", 1, merger_snapshot)
    with acceptance.database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha=GOOD,
            project_key="demo",
            issue_id="ENG-9",
            event_id="evt-provenance-1",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            # ``capture_state`` requires ALL ten fields, not just the
            # two package hashes -- software_revision/policy_hash/
            # experiment_id/variant_id must resolve too.
            software_revision="a1b2c3d",
            policy_hash="deadbeef",
            experiment_id="exp-1",
            variant_id="variant-a",
        )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    recorded = acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.attribution_source == "provenance"
    assert recorded.implementer_package_hash == implementer_snapshot.content_hash
    assert recorded.merger_package_hash == merger_snapshot.content_hash
    assert recorded.software_revision == "a1b2c3d"
    assert recorded.policy_hash == "deadbeef"
    assert recorded.experiment_id == "exp-1"
    assert recorded.variant_id == "variant-a"
    # No incompleteness to journal in the captured case.
    assert _events_of(acceptance, "candidate_attribution.incomplete") == []


@pytest.mark.asyncio
async def test_a_rowless_candidate_is_refused_at_review_with_the_typed_blocker(
    acceptance: Acceptance,
) -> None:
    """INFRA-293 (Sol fdcbbeb4 C01): a candidate with NO
    ``candidate_provenance`` row is never a safe legacy exception. It is
    refused at review with the typed ``provenance_missing`` blocker --
    no review, no settlement, no attribution, no merge -- rather than
    attributed ``'unknown'`` and merged as before."""

    from hermes_orchestrator.role_packages import (
        PROVENANCE_MISSING,
        ProvenanceIncomplete,
    )

    with pytest.raises(ProvenanceIncomplete) as raised:
        await acceptance.submit("ENG-9", sha=GOOD, provenance=False)

    assert raised.value.reason_code == PROVENANCE_MISSING
    assert acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9") is None
    assert acceptance.database.scalar("SELECT count(*) FROM reviews") == 0
    assert acceptance.database.scalar("SELECT count(*) FROM merge_settlements") == 0
    assert acceptance.github.merge_calls == []


@pytest.mark.asyncio
async def test_a_rowless_candidate_is_refused_before_any_live_context_is_consulted(
    acceptance: Acceptance,
) -> None:
    """INFRA-215 (legacy-unknown, role_packages.py 'record_attribution'):
    a legacy candidate -- nobody captured ``candidate_provenance`` for
    it at emission -- must never be attributed from whatever happens to
    be live at review time. Deliberately change the current activation
    git_sha, the wired throughput policy/experiment context, AND bind a
    seat -- none of it is historical evidence of what actually produced
    THIS candidate, so attribution still records every origin field as
    ``None`` with ``attribution_source == 'unknown'``."""

    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO runtime_activations("
            "activation_id, schema_version, generation, binary_path, "
            "checkout_root, git_sha, database_schema, state, reason, "
            "activated_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "activation-changed",
                1,
                1,
                "/bin/hermes",
                "/repo",
                "c" * 40,
                acceptance.database.schema_version(),
                "active",
                None,
                "2026-09-07T00:00:00+00:00",
                "2026-09-07T00:00:00+00:00",
            ),
        )

    # A live, bound seat -- present in seat_package_bindings, but
    # ReviewService.record_verdict_in still calls record_attribution
    # with implementer_seat=None/merger_seat=None either way. Binding
    # one here proves a legacy candidate never picks it up regardless.
    store = RolePackageStore(acceptance.database)
    store.bind("cell-1", 1, _snapshot("changed-implementer-v1"))

    # A different, live-wired throughput policy/experiment context --
    # exactly the kind of review-time state that must never fill in a
    # legacy candidate's origin.
    acceptance.service.attribution = lambda project_key: AttributionContext(
        software_revision="c" * 40,
        policy={"max_slices": 3},
        experiment_id="exp-changed",
        variant_id="variant-changed",
    )

    from hermes_orchestrator.role_packages import ProvenanceIncomplete

    # INFRA-293: the rowless candidate is refused before any of that live
    # context could ever be consulted -- nothing is attributed at all.
    with pytest.raises(ProvenanceIncomplete):
        await acceptance.submit("ENG-9", sha=GOOD, provenance=False)

    assert acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9") is None
    assert acceptance.database.scalar("SELECT count(*) FROM reviews") == 0


@pytest.mark.asyncio
async def test_record_verdict_still_commits_and_journals_incomplete_provenance(
    acceptance: Acceptance,
) -> None:
    """A ``candidate_provenance`` row that only PARTIALLY captured this
    candidate's producer identity (the merger binding never resolved)
    must never be recorded as an attribution with a null/ambiguous
    package hash: ``record_attribution`` refuses with
    :class:`AttributionIncomplete`, ``ReviewService`` journals exactly
    one durable ``candidate_attribution.incomplete`` event naming the
    candidate, and the review itself still commits -- attribution never
    blocks a verdict."""

    store = RolePackageStore(acceptance.database)
    implementer_snapshot = _snapshot("implementer-v1")
    store.bind("cell-1", 1, implementer_snapshot)
    with acceptance.database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha=GOOD,
            project_key="demo",
            issue_id="ENG-9",
            event_id="evt-provenance-2",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id=None,
            merger_generation=None,
            merger_package_hash=None,
        )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    # Attribution incompleteness never blocks the verdict: the candidate
    # still merges exactly as it would with no provenance row at all.
    assert outcome.state == "merged"
    review_row = acceptance.database.execute(
        "SELECT state FROM reviews WHERE issue_id = 'ENG-9' AND reviewed_sha = ?",
        (GOOD,),
    ).fetchone()
    assert review_row is not None
    assert review_row["state"] == "merged"

    # No attribution row was ever recorded for this key -- a null/
    # ambiguous producer identity is never persisted as if it were
    # trustworthy.
    assert acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9") is None

    incomplete_events = _events_of(acceptance, "candidate_attribution.incomplete")
    assert len(incomplete_events) == 1
    assert incomplete_events[0]["issue_id"] == "ENG-9"
    assert incomplete_events[0]["reviewed_sha"] == GOOD
    assert "reason" in incomplete_events[0]


@pytest.mark.asyncio
async def test_record_verdict_ignores_a_wired_review_time_context_when_captured(
    acceptance: Acceptance,
) -> None:
    """Even when ``ReviewService.attribution`` (a live, wired
    review-time context callback) supplies DIFFERENT software_revision/
    policy/experiment/variant values, a captured ``candidate_provenance``
    row for this exact candidate is the sole authority -- review-time
    state can neither overwrite nor fill in what was frozen at
    emission."""

    store = RolePackageStore(acceptance.database)
    implementer_snapshot = _snapshot("implementer-v1")
    merger_snapshot = _snapshot("merger-v1")
    store.bind("cell-1", 1, implementer_snapshot)
    store.bind("thr_sol", 1, merger_snapshot)
    with acceptance.database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha=GOOD,
            project_key="demo",
            issue_id="ENG-9",
            event_id="evt-provenance-3",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="emitted-sha",
            policy_hash="emitted-policy-hash",
            experiment_id="exp-emitted",
            variant_id="variant-emitted",
        )

    acceptance.service.attribution = lambda project_key: AttributionContext(
        software_revision="review-time-sha",
        policy={"drifted": True},
        experiment_id="exp-drifted",
        variant_id="variant-drifted",
    )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    recorded = acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.attribution_source == "provenance"
    assert recorded.software_revision == "emitted-sha"
    assert recorded.policy_hash == "emitted-policy-hash"
    assert recorded.experiment_id == "exp-emitted"
    assert recorded.variant_id == "variant-emitted"


@pytest.mark.asyncio
async def test_record_verdict_calls_attribution_with_the_candidates_project_key(
    acceptance: Acceptance,
) -> None:
    """INFRA-215 integration fix: ``ReviewService`` always calls
    ``self.attribution(project_key)`` positionally with the exact
    candidate's OWN project -- never with zero arguments, and never
    dispatched by inspecting the callable's signature (an earlier,
    unsafe version of this wiring did that). A legacy callable shaped
    with its OWN unrelated default parameter, adapted EXPLICITLY here
    with a closure that ignores ``project_key`` before delegating,
    proves the explicit call site never confuses ``project_key`` with
    that unrelated parameter."""

    calls: list[str] = []

    def legacy_source(unrelated: str = "untouched") -> AttributionContext:
        return AttributionContext(
            software_revision="legacy-sha",
            policy={"unrelated": unrelated},
            experiment_id="exp-legacy",
            variant_id="variant-legacy",
        )

    def spy(project_key: str) -> AttributionContext:
        calls.append(project_key)
        return legacy_source()

    acceptance.service.attribution = spy
    # INFRA-293: a fully captured row never consults the live callback, so
    # capture the implementer identity only -- the merger/cohort gap is
    # what still routes attribution through ``attribution(project_key)``.
    acceptance.seed_provenance("ENG-9", GOOD, captured=False)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert calls == ["demo"]


@pytest.mark.asyncio
async def test_record_verdict_records_from_provenance_when_the_live_callback_raises(
    acceptance: Acceptance,
) -> None:
    """INFRA-215 integration fix: a COMPLETE, captured
    ``candidate_provenance`` row is looked up FIRST and is the sole
    authority ``record_attribution`` consumes -- ``ReviewService``
    never even needs to invoke the live ``attribution`` callback for
    it, so a callback that RAISES must never prevent this already-
    authoritative frozen provenance from being projected into
    ``candidate_attributions``. The verdict still commits either way."""

    store = RolePackageStore(acceptance.database)
    implementer_snapshot = _snapshot("implementer-v1")
    merger_snapshot = _snapshot("merger-v1")
    store.bind("cell-1", 1, implementer_snapshot)
    store.bind("thr_sol", 1, merger_snapshot)
    with acceptance.database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha=GOOD,
            project_key="demo",
            issue_id="ENG-9",
            event_id="evt-provenance-4",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="emitted-sha",
            policy_hash="emitted-policy-hash",
            experiment_id="exp-emitted",
            variant_id="variant-emitted",
        )

    calls: list[str] = []

    def raising_attribution(project_key: str) -> AttributionContext:
        calls.append(project_key)
        raise RuntimeError("current-config resolver is unavailable")

    acceptance.service.attribution = raising_attribution

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    # The live resolver is never even invoked on the provenance-first
    # path -- it is looked up and found complete BEFORE any decision
    # to call ``self.attribution`` is made.
    assert calls == []

    recorded = acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9")
    assert recorded is not None
    assert recorded.attribution_source == "provenance"
    assert recorded.software_revision == "emitted-sha"
    assert recorded.policy_hash == "emitted-policy-hash"
    assert recorded.experiment_id == "exp-emitted"
    assert recorded.variant_id == "variant-emitted"


@pytest.mark.asyncio
async def test_a_rowless_candidate_never_reaches_the_attribution_callback(
    acceptance: Acceptance,
) -> None:
    """No ``candidate_provenance`` row exists (a legacy candidate): the
    live ``attribution`` callback IS invoked (there is nothing else to
    try), but when it raises, ``record_attribution`` must still run
    with ``context=None`` -- the explicit-unknown legacy fill this
    call already tolerates for an unwired callback -- rather than
    skipping attribution recording entirely. The verdict still
    commits."""

    from hermes_orchestrator.role_packages import ProvenanceIncomplete

    calls: list[str] = []

    def raising_attribution(project_key: str) -> AttributionContext:
        calls.append(project_key)
        raise RuntimeError("current-config resolver is unavailable")

    acceptance.service.attribution = raising_attribution

    # INFRA-293: a rowless candidate never reaches attribution at all --
    # the review is refused first, so the callback is never invoked.
    with pytest.raises(ProvenanceIncomplete):
        await acceptance.submit("ENG-9", sha=GOOD, provenance=False)

    assert calls == []
    assert acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9") is None


# --- INFRA-252: durable terminal-outcome delivery to the originating -------
# --- implementer session ----------------------------------------------------

SESSION = "22222222-2222-4222-8222-222222222222"
OTHER_SESSION = "33333333-3333-4333-8333-333333333333"


def _wire_terminal_outcomes(acceptance: Acceptance) -> ControlOperations:
    """Attach a durable ``ControlOperations`` store and the shared
    originating-seat resolver to an already-built ``Acceptance``
    harness -- exactly as ``merge_flow.build_merge_flow`` wires the
    live ``ReviewService``, but as post-construction public attributes
    (the same idiom this file's other tests use for
    ``acceptance.service.attribution``).

    INFRA-249 (Reviewer CI custody, A1): ``Acceptance`` builds its
    ``CiWindow`` with no explicit ``ci_policy`` callable, so it defaults
    (both the window's own and, through it, ``ReviewService.ci_policy``)
    to 'circleci' -- every merge in every test using this harness is now
    a CI-custody merge unless told otherwise. Every existing caller of
    this helper below is testing the settlement-RECEIPT/attribution
    machinery itself (its exact fields, its idempotency, its restart
    recovery), not CI-custody gating, so this pins policy 'none' here to
    keep their merge-time-settlement semantics byte-for-byte -- exactly
    what INFRA-249 promises 'none' preserves. A test that specifically
    exercises circleci custody re-overrides
    ``acceptance.service.ci_policy`` back to 'circleci' AFTER calling
    this helper.
    """

    control_operations = ControlOperations(
        acceptance.database, events=acceptance.events, now=lambda: NOW
    )
    acceptance.service.control_operations = control_operations
    acceptance.service.ci_policy = lambda _project_key: "none"

    def originating_seat(project_key: str, issue_id: str, candidate_sha: str) -> Any:
        return resolve_originating_seat(
            acceptance.database,
            acceptance.assignments,
            project_key,
            issue_id,
            candidate_sha,
        )

    acceptance.service.originating_seat = originating_seat
    return control_operations


def _assign(
    acceptance: Acceptance,
    *,
    issue_id: str,
    session_id: str = SESSION,
    cell_id: str = "cell-demo",
) -> None:
    with acceptance.database.transaction() as connection:
        acceptance.assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-a",
            instruction_id=f"chat-{issue_id}",
            queue_transition="queued->in_development",
        )


def _register_lease(
    acceptance: Acceptance,
    *,
    issue_id: str,
    writer_role: str = "sol",
    writer_ref: str | None = "thr_sol",
    submitted_candidate_sha: str | None = GOOD,
) -> None:
    leases = WorktreeLeases(
        acceptance.database, acceptance.events, now=lambda: NOW
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path="/repo/demo",
            path=f"/repo/demo-{issue_id.lower()}",
            branch=f"feature/{issue_id.lower()}",
            remote="origin",
        )
    )
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = ?, writer_ref = ?, "
            "submitted_candidate_sha = ? WHERE lease_id = ?",
            (writer_role, writer_ref, submitted_candidate_sha, lease.lease_id),
        )


def _settled_rows(acceptance: Acceptance) -> list[Any]:
    return acceptance.database.execute(
        "SELECT * FROM control_operations WHERE kind = 'review.settled' "
        "ORDER BY created_at ASC, rowid ASC"
    ).fetchall()


@pytest.mark.asyncio
async def test_ordinary_merge_records_one_review_settled_receipt_with_every_field(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    _register_lease(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    rows = _settled_rows(acceptance)
    assert len(rows) == 1
    row = rows[0]
    assert row["session_id"] == SESSION
    assert row["cell_id"] == "cell-demo"
    assert row["project_key"] == "demo"
    assert row["state"] == "published"
    assert row["dedup_key"] == "review.settled:review:demo:evt-1"
    result = json.loads(row["result_json"])
    assert result == {
        "issue_id": "ENG-9",
        "event_id": "evt-1",
        "review_id": "review:demo:evt-1",
        "candidate_sha": GOOD,
        "reviewed_sha": GOOD,
        "pr_number": 14,
        "merge_sha": merge_sha_for(GOOD),
        "repository": REPOSITORY,
        "branch": "feature/eng-9",
        "outcome": "merged",
        "lease": {
            "writer_role": "sol",
            "writer_ref": "thr_sol",
            "submitted_candidate_sha": GOOD,
        },
        "activation": {"state": "pending"},
        # INFRA-293: every reviewed candidate carries captured provenance,
        # so the receipt origin is the frozen producing seat, never the
        # legacy assignment fallback.
        "origin_source": "provenance",
        "settled_at": NOW.isoformat(),
    }


@pytest.mark.asyncio
async def test_no_live_lease_reports_a_null_lease_disposition(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)
    assert json.loads(row["result_json"])["lease"] is None


@pytest.mark.asyncio
async def test_reviewer_mechanical_fix_receipt_carries_both_shas(
    acceptance: Acceptance,
) -> None:
    """The wake's own recorded ``candidate_sha`` (``wake_deliveries``)
    can differ from the review's ``reviewed_sha`` when a reviewer
    mechanical fix landed on the reviewed head -- the receipt must
    carry both, distinctly."""

    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    original_submitted = "orig1".ljust(40, "f")

    event, branch, number = acceptance.prepare("ENG-9", GOOD)
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    # Simulate the mechanical fix: the wake's durable delivery row keeps
    # recording the ORIGINALLY submitted candidate, distinct from the
    # head this review actually proves and merges. Mutated only AFTER
    # admission -- admission's own compare-and-swap requires the row's
    # ``candidate_sha`` to still match the delivered event exactly.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET candidate_sha = ? "
            "WHERE project_key = ? AND event_id = ?",
            (original_submitted, "demo", event.event_id),
        )
    binding = VerdictBinding(
        repository=REPOSITORY, branch=branch, reviewed_sha=GOOD
    )
    document = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": GOOD,
        "packets": [],
    }
    verdict = parse_verdict(
        json.dumps(document), expected=binding
    ).with_pr_number(number)
    try:
        outcome = await acceptance.service.complete_review(
            admitted, "ENG-9", verdict
        )
    finally:
        assert acceptance.merger.complete_admitted_wake("demo", event.event_id)

    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)
    result = json.loads(row["result_json"])
    assert result["candidate_sha"] == original_submitted
    assert result["reviewed_sha"] == GOOD
    assert result["candidate_sha"] != result["reviewed_sha"]


@pytest.mark.asyncio
async def test_wrong_project_wake_never_supplies_the_candidate_sha(
    acceptance: Acceptance,
) -> None:
    """INFRA-252 (Sol exact-identity correction): ``wake_deliveries`` is
    keyed by ``(project_key, event_id)`` -- a same-numbered event id
    seeded under a DIFFERENT project must never leak its candidate SHA
    into this receipt."""

    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    foreign_sha = "f00d".ljust(40, "f")
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, created_at, "
            "updated_at) VALUES ('other-project', 'evt-1', "
            "'FABLE_READY', 'ENG-9', ?, ?, 'feature/eng-9', "
            "'/tmp/other.json', 'digest', 0, 0, 0, 0, 0, 'delivered', "
            "?, ?)",
            (foreign_sha, "b" * 40, NOW.isoformat(), NOW.isoformat()),
        )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)
    result = json.loads(row["result_json"])
    assert result["candidate_sha"] == GOOD
    assert result["candidate_sha"] != foreign_sha


@pytest.mark.asyncio
async def test_replaying_the_settlement_receipt_records_nothing_new(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert len(_settled_rows(acceptance)) == 1

    # A direct replay of the receipt-recording step -- reconciliation
    # re-driving an already-``merged`` review's settlement tail -- must
    # never insert a second row for the same review.
    record = acceptance.service._get("review:demo:evt-1")
    with acceptance.database.transaction() as connection:
        acceptance.service._record_review_settled_in(
            connection, record, record.merge_sha
        )

    assert len(_settled_rows(acceptance)) == 1


@pytest.mark.asyncio
async def test_two_distinct_reviews_each_record_their_own_receipt(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9", session_id=SESSION, cell_id="cell-a")
    _assign(
        acceptance,
        issue_id="ENG-10",
        session_id=OTHER_SESSION,
        cell_id="cell-b",
    )

    first = await acceptance.submit("ENG-9", sha=GOOD)
    second = await acceptance.submit("ENG-10", sha=THIRD)

    assert first.state == "merged"
    assert second.state == "merged"
    rows = _settled_rows(acceptance)
    assert len(rows) == 2
    by_issue = {
        json.loads(row["result_json"])["issue_id"]: row for row in rows
    }
    assert set(by_issue) == {"ENG-9", "ENG-10"}
    assert by_issue["ENG-9"]["session_id"] == SESSION
    assert by_issue["ENG-10"]["session_id"] == OTHER_SESSION


@pytest.mark.asyncio
async def test_unwired_control_operations_records_nothing(
    acceptance: Acceptance,
) -> None:
    """``control_operations`` defaults to ``None`` -- every existing
    caller's behavior is unchanged: no receipt, no exception."""

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM control_operations")
        == 0
    )


@pytest.mark.asyncio
async def test_no_originating_seat_records_nothing_and_never_blocks_the_merge(
    acceptance: Acceptance,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Neither an assignment packet nor an active development cell
    resolves an originating seat: the merge still completes, nothing
    is recorded, and the miss is logged rather than swallowed."""

    _wire_terminal_outcomes(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert _settled_rows(acceptance) == []
    captured = capsys.readouterr()
    assert "review.settled" in captured.err
    assert "ENG-9" in captured.err


@pytest.mark.asyncio
async def test_falls_back_to_the_active_development_cell_with_no_assignment(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    acceptance.seat_cell(cell_id="cell-demo", session_id=SESSION)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)
    assert row["cell_id"] == "cell-demo"
    assert row["session_id"] == SESSION


@pytest.mark.asyncio
async def test_terminal_outcome_stays_visible_until_semantically_consumed(
    acceptance: Acceptance,
) -> None:
    """The resume/reconcile read: a lead that missed the wake sees the
    receipt in ``work_context(...)["terminal_outcomes"]`` on its next
    turn. Acknowledging the TRANSPORT envelope (``intake-ack`` /
    ``ControlOperations.acknowledge``) must NOT remove it -- only
    ``consume_outcome`` (the implementer's durable confirmation that it
    acted on the outcome) does."""

    control_operations = _wire_terminal_outcomes(acceptance)
    acceptance.seat_cell(cell_id="cell-demo", session_id=SESSION)
    _assign(acceptance, issue_id="ENG-9", session_id=SESSION, cell_id="cell-demo")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    context = work_context(
        acceptance.database, SESSION, cell_id="cell-demo", slot_limits=lambda _p: 6
    )
    assert context is not None
    outcomes = context["terminal_outcomes"]
    assert len(outcomes) == 1
    assert outcomes[0]["kind"] == "review.settled"
    assert outcomes[0]["issue_id"] == "ENG-9"
    assert outcomes[0]["state"] == "published"
    # The candidate/review state this outcome reports is already
    # refreshed and readable BEFORE any consumption happens -- an
    # implementer session can act on it before ever touching either
    # the transport ack or the semantic consume.
    assert outcomes[0]["result"]["outcome"] == "merged"
    review_row = acceptance.database.execute(
        "SELECT state FROM reviews WHERE review_id = ?",
        (outcomes[0]["result"]["review_id"],),
    ).fetchone()
    assert review_row is not None
    assert review_row["state"] == "merged"

    [row] = _settled_rows(acceptance)

    # The transport envelope ACK alone changes nothing here.
    assert control_operations.acknowledge(
        row["operation_id"], session_id=SESSION
    )
    still_visible = work_context(
        acceptance.database, SESSION, cell_id="cell-demo", slot_limits=lambda _p: 6
    )
    assert still_visible is not None
    still_outcomes = still_visible["terminal_outcomes"]
    assert len(still_outcomes) == 1
    assert still_outcomes[0]["state"] == "acknowledged"

    # Duplicate consumption is idempotent.
    assert control_operations.consume_outcome(
        row["operation_id"], session_id=SESSION
    )
    assert control_operations.consume_outcome(
        row["operation_id"], session_id=SESSION
    )

    after = work_context(
        acceptance.database, SESSION, cell_id="cell-demo", slot_limits=lambda _p: 6
    )
    assert after is not None
    assert after["terminal_outcomes"] == []


@pytest.mark.asyncio
async def test_consume_outcome_refuses_a_foreign_or_stale_session(
    acceptance: Acceptance,
) -> None:
    control_operations = _wire_terminal_outcomes(acceptance)
    acceptance.seat_cell(cell_id="cell-demo", session_id=SESSION)
    _assign(acceptance, issue_id="ENG-9", session_id=SESSION, cell_id="cell-demo")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)

    assert not control_operations.consume_outcome(
        row["operation_id"], session_id=OTHER_SESSION
    )
    context = work_context(
        acceptance.database, SESSION, cell_id="cell-demo", slot_limits=lambda _p: 6
    )
    assert context is not None
    assert len(context["terminal_outcomes"]) == 1


@pytest.mark.asyncio
async def test_reassignment_after_emission_preserves_the_frozen_origin(
    acceptance: Acceptance,
) -> None:
    """INFRA-252 (Sol origin-binding correction): a candidate emitted
    from ``cell-origin``/``SESSION`` whose issue is REASSIGNED to a
    different cell/session before the merge lands must still deliver
    the receipt to the ORIGINAL seat -- never the new occupant --
    because ``candidate_provenance`` froze the producer at emission."""

    from hermes_orchestrator.role_packages import RolePackageStore

    _wire_terminal_outcomes(acceptance)
    # ``resolve_originating_seat`` joins the frozen worker binding back
    # to ``project_cells`` -- ``cell_id`` is that table's primary key,
    # so this is the one durable fact tying "cell-origin" to "demo".
    acceptance.seat_cell(cell_id="cell-origin", session_id=SESSION)
    _assign(
        acceptance, issue_id="ENG-9", session_id=SESSION, cell_id="cell-origin"
    )

    event, branch, number = acceptance.prepare("ENG-9", GOOD, provenance=False)
    provenance_store = RolePackageStore(acceptance.database, now=lambda: NOW)
    # INFRA-293: the implementer identity must be complete for the
    # candidate to be reviewed at all; the origin binding under test is
    # unchanged by the package hash.
    origin_snapshot = _snapshot("implementer-origin-v1")
    provenance_store.bind("cell-origin", 1, origin_snapshot)
    with acceptance.database.transaction() as connection:
        provenance_store.record_provenance_in(
            connection,
            candidate_sha=GOOD,
            project_key="demo",
            issue_id="ENG-9",
            event_id=event.event_id,
            implementer_seat_id="cell-origin",
            implementer_generation=1,
            implementer_package_hash=origin_snapshot.content_hash,
        )
        # The durable ``(cell_id, generation) -> session_id`` binding
        # ``resolve_originating_seat`` validates ``implementer_
        # generation`` against.
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, "
            "profile_alias, cmux_surface_uuid, state, bound_at, "
            "retired_at, retired_reason) VALUES "
            "('binding-cell-origin-1', 'cell-origin', 1, ?, 'max-a', "
            "NULL, 'retired', ?, ?, NULL)",
            (SESSION, NOW.isoformat(), NOW.isoformat()),
        )

    # Rotation: the issue's cell is reassigned to a DIFFERENT seat
    # AFTER emission, before the merge is driven.
    _assign(
        acceptance, issue_id="ENG-9", session_id=OTHER_SESSION, cell_id="cell-new"
    )

    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=GOOD)
    document = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": GOOD,
        "packets": [],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        number
    )
    try:
        outcome = await acceptance.service.complete_review(admitted, "ENG-9", verdict)
    finally:
        assert acceptance.merger.complete_admitted_wake("demo", event.event_id)

    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)
    assert row["cell_id"] == "cell-origin"
    assert row["session_id"] == SESSION
    result = json.loads(row["result_json"])
    assert result["origin_source"] == "provenance"


@pytest.mark.asyncio
async def test_reconcile_missing_outcomes_repairs_a_crash_before_the_receipt(
    acceptance: Acceptance,
) -> None:
    """INFRA-252 (Sol restart-safety correction): a review already
    durably ``merged`` -- simulating a crash between the OLD (pre-fix)
    separate transition and receipt, or a review settled through
    ``reconcile_external_merge``'s already-merged replay branch, which
    performs no fresh mutation of its own -- but missing its
    ``review.settled`` receipt entirely is repaired by
    ``reconcile_missing_outcomes``, exactly once."""

    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)
    # Simulate the crash: the receipt was never recorded for this
    # review in THIS (hypothetical prior) process life.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "DELETE FROM control_operations WHERE operation_id = ?",
            (row["operation_id"],),
        )
    assert _settled_rows(acceptance) == []

    repaired = acceptance.service.reconcile_missing_outcomes("demo")

    assert repaired == 1
    rows = _settled_rows(acceptance)
    assert len(rows) == 1
    assert rows[0]["dedup_key"] == "review.settled:review:demo:evt-1"

    # Idempotent: nothing left to repair.
    assert acceptance.service.reconcile_missing_outcomes("demo") == 0
    assert len(_settled_rows(acceptance)) == 1


@pytest.mark.asyncio
async def test_reconcile_missing_outcomes_is_scoped_to_its_own_project(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    with acceptance.database.transaction() as connection:
        connection.execute("DELETE FROM control_operations")

    assert acceptance.service.reconcile_missing_outcomes("other-project") == 0
    assert _settled_rows(acceptance) == []


# --- INFRA-249 (Reviewer CI custody, A1) ------------------------------------


def _circleci_policy(acceptance: Acceptance) -> None:
    """Pin the harness to CI policy 'circleci' -- the ``CiWindow`` built
    by ``Acceptance`` already defaults to this, so this is only needed
    to override a prior ``_wire_terminal_outcomes`` call, which pins
    'none' for its own (orthogonal) callers."""

    acceptance.service.ci_policy = lambda _project_key: "circleci"


def _wire_real_lead_outbox(acceptance: Acceptance) -> LeadCorrectionOutbox:
    """Swap the harness's recording fake lead for the REAL durable
    outbox -- needed to reproduce (and prove fixed) the live strict
    ``required_tests`` validation the fake never applies, and required
    by :meth:`ReviewService.escalate_ci_failure_in`, which calls
    ``lead.deliver_in`` unconditionally (a Protocol-required method, not
    gated behind ``lead_supports_transactional_delivery``)."""

    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda issue_id: acceptance.queue.get(issue_id).project_key,
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    acceptance.service.lead_supports_transactional_delivery = True
    return outbox


def _event_count(acceptance: Acceptance) -> int:
    return int(acceptance.database.scalar("SELECT COUNT(*) FROM events"))


@pytest.mark.asyncio
async def test_circleci_policy_merge_leaves_lease_sol_and_records_ci_pending(
    acceptance: Acceptance,
) -> None:
    """A1: under policy 'circleci' (the harness default), a proven merge
    neither returns the Sol writer nor records ``review.settled`` --
    instead it appends one ``review.ci_pending`` event naming the
    merge, and the lease stays writer sol at the reviewed sha."""

    _wire_terminal_outcomes(acceptance)
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert _settled_rows(acceptance) == []
    pending = _events_of(acceptance, "review.ci_pending")
    assert len(pending) == 1
    assert pending[0] == {
        "issue_id": "ENG-9",
        "merge_sha": outcome.merge_sha,
        "reviewed_sha": GOOD,
        "pr_number": 14,
    }
    lease_row = acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        ("ENG-9",),
    ).fetchone()
    assert lease_row["writer_role"] == "sol"
    assert lease_row["submitted_candidate_sha"] == GOOD


@pytest.mark.asyncio
async def test_policy_none_settles_at_merge_exactly_as_before(
    acceptance: Acceptance,
) -> None:
    """Contrast case: policy 'none' keeps merge-time settlement -- no
    ``review.ci_pending`` event, ``review.settled`` recorded immediately,
    the lease returns to fable at merge."""

    _wire_terminal_outcomes(acceptance)  # pins policy 'none'
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"
    assert len(_settled_rows(acceptance)) == 1
    assert _events_of(acceptance, "review.ci_pending") == []
    lease_row = acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        ("ENG-9",),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    assert lease_row["submitted_candidate_sha"] is None


@pytest.mark.asyncio
async def test_settle_ci_outcomes_settles_once_the_ledger_resolves_and_is_idempotent(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert _settled_rows(acceptance) == []
    assert acceptance.service.settle_ci_outcomes("demo") == ()

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    decision = acceptance.window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert decision.resolved == (outcome.merge_sha,)
    assert _settled_rows(acceptance) == []

    settled = acceptance.service.settle_ci_outcomes("demo")

    assert settled == (outcome.review_id,)
    [row] = _settled_rows(acceptance)
    assert row["dedup_key"] == f"review.settled:{outcome.review_id}"
    result = json.loads(row["result_json"])
    assert result["merge_sha"] == outcome.merge_sha
    assert result["reviewed_sha"] == GOOD
    lease_row = acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        ("ENG-9",),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    assert lease_row["submitted_candidate_sha"] is None
    ci_settled = _events_of(acceptance, "review.ci_settled")
    assert ci_settled == [
        {
            "issue_id": "ENG-9",
            "merge_sha": outcome.merge_sha,
            "reviewed_sha": GOOD,
            "resolved_merge_sha": outcome.merge_sha,
        }
    ]

    # Idempotent: a second call over unchanged committed state writes
    # nothing at all -- byte-identical receipt row, unchanged total
    # event count.
    events_before = _event_count(acceptance)
    again = acceptance.service.settle_ci_outcomes("demo")
    assert again == ()
    assert _event_count(acceptance) == events_before
    [row_after] = _settled_rows(acceptance)
    assert row_after["operation_id"] == row["operation_id"]
    assert row_after["result_json"] == row["result_json"]
    assert row_after["state"] == row["state"]


@pytest.mark.asyncio
async def test_settle_ci_outcomes_re_proves_inside_its_transaction_against_a_concurrent_settler(  # noqa: E501
    acceptance: Acceptance, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Operator review (INFRA-249 Part A): the owed predicate is re-proven
    # INSIDE the settling BEGIN IMMEDIATE transaction. A concurrent
    # settler that lands its marker between this call's read-only
    # pre-check and its transaction leaves this call with nothing to
    # write: no second marker, no second receipt attempt, no lease write.
    _wire_terminal_outcomes(acceptance)
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    acceptance.window.reconcile_at_intake("demo")
    service = acceptance.service
    real_resolution = service._ci_resolution

    def racing_resolution(project_key: str, merge_sha: str) -> str | None:
        resolved = real_resolution(project_key, merge_sha)
        # The concurrent settler wins between the pre-check and the write.
        first = acceptance.service.__class__.settle_ci_outcomes_report(
            _unraced_service, project_key
        )
        assert first.settled == (outcome.review_id,)
        return resolved

    _unraced_service = service
    monkeypatch.setattr(service, "_ci_resolution", racing_resolution)
    # Guard against infinite recursion: the inner call must not re-enter
    # the patched resolution.
    calls = {"n": 0}

    def guarded(project_key: str, merge_sha: str) -> str | None:
        calls["n"] += 1
        if calls["n"] > 1:
            return real_resolution(project_key, merge_sha)
        return racing_resolution(project_key, merge_sha)

    monkeypatch.setattr(service, "_ci_resolution", guarded)

    second = service.settle_ci_outcomes_report("demo")

    assert second.settled == () and second.blocked == ()
    assert len(_events_of(acceptance, "review.ci_settled")) == 1
    assert len(_settled_rows(acceptance)) == 1


@pytest.mark.asyncio
async def test_settle_ci_outcomes_refuses_explicitly_when_the_receipt_cannot_be_recorded(  # noqa: E501
    acceptance: Acceptance,
) -> None:
    # Operator review (INFRA-249 Part A): a settlement whose review.settled
    # receipt cannot be recorded is refused EXPLICITLY -- the lease stays
    # Sol's, no ci_settled marker, the review is reported blocked with its
    # reason, and one review.ci_settlement_blocked event is journaled
    # (deduplicated on repeat). Wiring the sink then settles once.
    control_operations = _wire_terminal_outcomes(acceptance)
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    acceptance.window.reconcile_at_intake("demo")
    acceptance.service.control_operations = None  # the sink is gone

    report = acceptance.service.settle_ci_outcomes_report("demo")

    assert report.settled == ()
    assert [review_id for review_id, _ in report.blocked] == [outcome.review_id]
    assert "receipt sink" in report.blocked[0][1]
    lease_row = acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        ("ENG-9",),
    ).fetchone()
    assert lease_row["writer_role"] == "sol"
    assert lease_row["submitted_candidate_sha"] == GOOD
    assert _events_of(acceptance, "review.ci_settled") == []
    assert _settled_rows(acceptance) == []
    blocked_events = _events_of(acceptance, "review.ci_settlement_blocked")
    assert len(blocked_events) == 1
    assert blocked_events[0]["issue_id"] == "ENG-9"
    events_before = _event_count(acceptance)
    repeat = acceptance.service.settle_ci_outcomes_report("demo")
    assert repeat.blocked == report.blocked
    assert _event_count(acceptance) == events_before  # deduplicated

    acceptance.service.control_operations = control_operations
    recovered = acceptance.service.settle_ci_outcomes_report("demo")

    assert recovered.settled == (outcome.review_id,) and recovered.blocked == ()
    assert len(_settled_rows(acceptance)) == 1
    assert len(_events_of(acceptance, "review.ci_settled")) == 1
    lease_after = acceptance.database.execute(
        "SELECT writer_role FROM worktree_leases WHERE issue_id = ?", ("ENG-9",)
    ).fetchone()
    assert lease_after["writer_role"] == "builder"


@pytest.mark.asyncio
async def test_reconcile_merged_leases_skips_a_still_unresolved_circleci_review(
    acceptance: Acceptance,
) -> None:
    """A1: ``reconcile_merged_leases`` must never pre-empt CI custody --
    a 'merged' review under policy circleci whose ledger row has not yet
    resolved keeps its lease writer sol until ``settle_ci_outcomes``
    returns it."""

    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    repaired = await acceptance.service.reconcile_merged_leases("demo")

    assert repaired == ()
    lease_row = acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        ("ENG-9",),
    ).fetchone()
    assert lease_row["writer_role"] == "sol"
    assert lease_row["submitted_candidate_sha"] == GOOD


@pytest.mark.asyncio
async def test_reconcile_missing_outcomes_skips_a_still_unresolved_circleci_review(
    acceptance: Acceptance,
) -> None:
    """A1: ``reconcile_missing_outcomes`` must not invent a receipt for a
    'merged' review under policy circleci whose ledger row has not yet
    resolved -- ``settle_ci_outcomes`` owns that receipt."""

    acceptance.service.control_operations = ControlOperations(
        acceptance.database, events=acceptance.events, now=lambda: NOW
    )
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert _settled_rows(acceptance) == []

    repaired = acceptance.service.reconcile_missing_outcomes("demo")

    assert repaired == 0
    assert _settled_rows(acceptance) == []


# --- INFRA-249 coordinator regression: ``reject_from_qa`` atomicity --------


@pytest.mark.asyncio
async def test_reject_from_qa_delivery_refusal_leaves_the_review_untouched(
    acceptance: Acceptance,
) -> None:
    """Live evidence (gen 238 restart, PR 3537): the old ``reject_from_qa``
    persisted ``reviews.state = 'qa_rejected'`` BEFORE delivering its
    correction; when the outbox's own strict validation refused a packet
    with an empty ``required_tests``, only the correction rolled back,
    stranding the review ``qa_rejected`` with no correction ever
    delivered. The fix: the state transition and the delivery insert now
    share ONE transaction, over the REAL outbox (not the recording
    fake), so a refusal rolls back everything -- the review stays
    exactly as found, and the total event count is unchanged."""

    outcome = await acceptance.submit("ENG-10", sha=GOOD, qa_origin="ryan_assigned")
    _wire_real_lead_outbox(acceptance)

    def broken_packet(
        record: Any, *, reason: str, evidence: str
    ) -> CorrectionPacket:
        return CorrectionPacket(
            severity="Critical",
            repository=record.repository,
            branch=record.branch,
            pr_number=record.pr_number,
            reviewed_sha=record.reviewed_sha,
            evidence=reason,
            acceptance_criterion="QA acceptance of the merged change",
            required_correction=(
                "Correct the QA-rejected behaviour and submit a new "
                f"candidate; QA evidence: {evidence}"
            ),
            required_tests=(),  # the exact live shape that must refuse
        )

    acceptance.service._qa_rejection_packet = broken_packet

    events_before = _event_count(acceptance)
    review_before = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )

    with pytest.raises(CorrectionPayloadError):
        await acceptance.service.reject_from_qa(
            "ENG-10", reason="settings page still 500s", evidence="QA-run-42"
        )

    review_after = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )
    assert review_after == review_before
    assert review_after["state"] == "merged"
    assert _event_count(acceptance) == events_before
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections") == 0
    )


@pytest.mark.asyncio
async def test_reject_from_qa_reuses_the_stored_ci_failure_packet(
    acceptance: Acceptance,
) -> None:
    """When a stored CircleCI failure packet exists for this exact merge,
    ``reject_from_qa`` reuses it verbatim -- carrying CircleCI's own
    non-empty ``required_tests`` evidence -- instead of the generic
    filler packet."""

    _circleci_policy(acceptance)
    outbox = _wire_real_lead_outbox(acceptance)
    _assign(acceptance, issue_id="ENG-10")

    outcome = await acceptance.submit(
        "ENG-10", sha=GOOD, qa_origin="ryan_assigned"
    )
    assert outcome.state == "merged"

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=("job pytest failed",),
    )
    decision = acceptance.window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    stored_packet = acceptance.window.failure_packet("demo", outcome.merge_sha)
    assert stored_packet is not None

    rejection = await acceptance.service.reject_from_qa(
        "ENG-10", reason="ryan says no", evidence="QA-run-9"
    )

    assert rejection.state == "qa_rejected"
    [correction] = outbox.pending("demo")
    assert correction.packets[0].required_tests == stored_packet.required_tests
    assert correction.packets[0].evidence == stored_packet.evidence


@pytest.mark.asyncio
async def test_rejecting_unmerged_work_still_fails_closed_with_the_real_outbox(
    acceptance: Acceptance,
) -> None:
    _wire_real_lead_outbox(acceptance)

    with pytest.raises(ValueError, match="merged"):
        await acceptance.service.reject_from_qa(
            "ENG-9", reason="nothing merged", evidence="none"
        )


# --- INFRA-249 coordinator addition: escalate_ci_failure_in ----------------


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_delivers_and_returns_the_lease(
    acceptance: Acceptance,
) -> None:
    _circleci_policy(acceptance)
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")
    outbox = _wire_real_lead_outbox(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=("pipeline 9 workflow build-test failed",),
    )
    decision = acceptance.window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"

    with acceptance.database.transaction() as connection:
        record, correction = acceptance.service.escalate_ci_failure_in(
            connection,
            "demo",
            outcome.merge_sha,
            reason="judgment call: needs a redesign",
        )

    assert record.review_id == outcome.review_id
    assert correction.source == "ci_failure"
    assert correction.reviewed_sha == GOOD
    assert list(correction.packets[0].required_tests)

    events = _events_of(acceptance, "review.ci_escalated")
    assert events == [
        {
            "issue_id": "ENG-9",
            "merge_sha": outcome.merge_sha,
            "origin_merge_sha": outcome.merge_sha,
            "reviewed_sha": GOOD,
            "reason": "judgment call: needs a redesign",
            # INFRA-446 critique F5: the state the escalation moved the
            # issue OUT of, so the cancelled-failure re-classification
            # can be its exact inverse instead of always returning the
            # issue to post_merge_acceptance.
            "prior_issue_state": "done",
        }
    ]
    lease_row = acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        ("ENG-9",),
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    assert lease_row["submitted_candidate_sha"] is None
    pending = outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].correction_id == correction.correction_id
    # Reviewer correction efca6e5e packet 4: the escalation IS the
    # canonical durable return to development -- review out of
    # ``merged``, issue durably in development, projection intent
    # journaled -- all in that one transaction.
    assert record.state == "qa_rejected"
    assert record.reason == "ci_escalated: judgment call: needs a redesign"
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    effect_id = f"linear:ENG-9:qa-rejected:{outcome.review_id}"
    intent = acceptance.database.execute(
        "SELECT state FROM external_effects WHERE effect_id = ?", (effect_id,)
    ).fetchone()
    assert intent is not None and intent["state"] == "pending"
    targets_before = list(acceptance.linear.targets)

    await acceptance.service.complete_ci_escalation(record)

    assert acceptance.linear.targets[len(targets_before):] == [
        ("ENG-9", "In Development", None)
    ] or acceptance.linear.targets[-1][0:2] == ("ENG-9", "In Development")
    completed = acceptance.database.execute(
        "SELECT state FROM external_effects WHERE effect_id = ?", (effect_id,)
    ).fetchone()
    assert completed["state"] != "pending"
    # Replaying the post-commit projection is a no-op.
    targets_after = list(acceptance.linear.targets)
    await acceptance.service.complete_ci_escalation(record)
    assert acceptance.linear.targets == targets_after
    # An identical second escalation refuses on the review CAS: one handoff.
    events_before = _event_count(acceptance)
    with (
        pytest.raises(ValueError, match=r"no merged review|no longer"),
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="again"
        )
    assert _event_count(acceptance) == events_before
    assert len(outbox.pending("demo")) == 1


@pytest.mark.asyncio
async def test_escalation_return_is_recovered_once_after_a_crash_before_projection(
    acceptance: Acceptance,
) -> None:
    # Reviewer correction efca6e5e packet 4: the transaction committed
    # (correction, writer handoff, queue transition, projection intent)
    # and the process died before the Linear projection. The ordinary
    # crash-recovery sweep projects it exactly once; a stale merged
    # completion cannot undo the rework state.
    _circleci_policy(acceptance)
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")
    _wire_real_lead_outbox(acceptance)
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed", evidence=("job x",)
    )
    acceptance.window.reconcile_at_intake("demo")
    with acceptance.database.transaction() as connection:
        record, _correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="needs a redesign"
        )
    # -- crash here: no complete_ci_escalation call --
    targets_before = list(acceptance.linear.targets)

    await acceptance.service.reconcile_returned_projections("demo")

    assert acceptance.linear.targets[-1][0:2] == ("ENG-9", "In Development")
    assert len(acceptance.linear.targets) == len(targets_before) + 1
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    # The stale merged-completion machinery finds no merged review to
    # complete: the rework state stands.
    await acceptance.service.reconcile_post_merge_projections("demo")
    await acceptance.service.reconcile_merged_leases("demo")
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    assert (
        acceptance.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()["state"]
        == "qa_rejected"
    )
    lease_row = acceptance.database.execute(
        "SELECT writer_role FROM worktree_leases WHERE issue_id = ?", ("ENG-9",)
    ).fetchone()
    assert lease_row["writer_role"] == "builder"
    targets_after = list(acceptance.linear.targets)
    await acceptance.service.reconcile_returned_projections("demo")
    await acceptance.service.complete_ci_escalation(record)
    assert acceptance.linear.targets == targets_after


@pytest.mark.asyncio
async def test_legacy_recovery_sweeps_never_partially_settle_a_ci_governed_review(
    acceptance: Acceptance,
) -> None:
    # Reviewer correction efca6e5e packet 2: with green CI but a failing
    # receipt/seat proof, the ordinary resume/reconciliation sweeps
    # release no writer and record no partial receipt; restoring the
    # proof yields ONE complete settlement, idempotent across the tick
    # and the legacy sweeps.
    control_operations = _wire_terminal_outcomes(acceptance)
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    acceptance.window.reconcile_at_intake("demo")
    acceptance.service.originating_seat = lambda *_args: None  # proof unavailable

    await acceptance.service.reconcile_merged_leases("demo")
    acceptance.service.reconcile_missing_outcomes("demo")
    await acceptance.service.resume_settlements("demo")

    lease_row = acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        ("ENG-9",),
    ).fetchone()
    assert lease_row["writer_role"] == "sol"
    assert lease_row["submitted_candidate_sha"] == GOOD
    assert _settled_rows(acceptance) == []
    assert _events_of(acceptance, "review.ci_settled") == []
    assert len(_events_of(acceptance, "review.ci_settlement_blocked")) == 1

    # Proof restored: the legacy sweep now routes through the strict
    # settlement -- one receipt, one lease transfer.
    def originating_seat(project_key: str, issue_id: str, candidate_sha: str) -> Any:
        return resolve_originating_seat(
            acceptance.database,
            acceptance.assignments,
            project_key,
            issue_id,
            candidate_sha,
        )

    acceptance.service.originating_seat = originating_seat
    acceptance.service.control_operations = control_operations
    repaired = await acceptance.service.reconcile_merged_leases("demo")

    assert repaired == (outcome.review_id,)
    assert len(_settled_rows(acceptance)) == 1
    assert len(_events_of(acceptance, "review.ci_settled")) == 1
    assert (
        acceptance.database.execute(
            "SELECT writer_role FROM worktree_leases WHERE issue_id = ?", ("ENG-9",)
        ).fetchone()["writer_role"]
        == "builder"
    )
    transfers = len(_events_of(acceptance, "worktree.writer_transferred"))
    events_before = _event_count(acceptance)
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    assert acceptance.service.reconcile_missing_outcomes("demo") == 0
    assert await acceptance.service.reconcile_merged_leases("demo") == ()
    assert _event_count(acceptance) == events_before
    assert len(_events_of(acceptance, "worktree.writer_transferred")) == transfers


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_refuses_with_no_stored_packet(
    acceptance: Acceptance,
) -> None:
    """INFRA-375 correction 558fe7f6 (G2): the ledger-identity check now
    runs BEFORE this packet-existence check (a never-failed item is
    reported by its true typed state instead -- see
    ``test_escalate_ci_failure_in_refuses_an_unresolved_origin_with_
    code``), so this defensive branch is exercised here for the one
    shape that still reaches it: a genuinely ``'failed'`` origin whose
    ``packet_json`` was somehow cleared (a corrupted row) -- forced
    directly since the real ``_transition`` never clears it itself."""

    outcome = await _merged_then_failed(acceptance)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE ci_merge_ledger SET packet_json = NULL "
            "WHERE project_key = 'demo' AND merge_sha = ?",
            (outcome.merge_sha,),
        )

    events_before = _event_count(acceptance)
    review_before = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )

    with (
        pytest.raises(ValueError, match="no stored CircleCI failure packet"),
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="x"
        )

    review_after = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )
    assert review_after == review_before
    assert _event_count(acceptance) == events_before
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections") == 0
    )


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_refuses_an_empty_required_tests_packet(
    acceptance: Acceptance,
) -> None:
    _circleci_policy(acceptance)
    _wire_real_lead_outbox(acceptance)
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    # Force the malformed stored shape a legacy/corrupt row could carry.
    stored = acceptance.database.execute(
        "SELECT packet_json FROM ci_merge_ledger WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (outcome.merge_sha,),
    ).fetchone()
    packet_dict = json.loads(str(stored["packet_json"]))
    packet_dict["required_tests"] = []
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE ci_merge_ledger SET packet_json = ? "
            "WHERE project_key = 'demo' AND merge_sha = ?",
            (json.dumps(packet_dict), outcome.merge_sha),
        )

    events_before = _event_count(acceptance)

    with (
        pytest.raises(ValueError, match="required_tests"),
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="x"
        )

    assert _event_count(acceptance) == events_before
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections") == 0
    )
    row = acceptance.database.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (outcome.merge_sha,),
    ).fetchone()
    assert row["state"] == "failed"


def _corrective(
    merge_sha: str, *, head: str, number: int, branch: str
) -> ProvenMerge:
    return ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=number,
        candidate_sha=head,
        candidate_branch=branch,
        merge_sha=merge_sha,
        integration_branch="main",
        relation="exact_pr_binding",
    )


async def _merged_then_failed(acceptance: Acceptance) -> Any:
    """ENG-9 merged under CI custody (lease sol, receipt owed), then its
    merge fails CI: the failed original ``A`` of every lineage test."""

    _wire_terminal_outcomes(acceptance)
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")
    acceptance.ci_outbox = _wire_real_lead_outbox(acceptance)
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed", evidence=("job a",)
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    return outcome


def _next_event_id(acceptance: Acceptance) -> str:
    """The event id the harness's NEXT ``submit`` will mint -- the exact
    wake event an authorized rework's ledger binding must name."""

    return f"evt-{acceptance._events + 1}"


def _rework_manifest(
    event_id: str, *, issue_id: str, branch: str, candidate_sha: str
) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_REWORK_READY",
        candidate_sha=candidate_sha,
        base_sha="4" * 40,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at="2026-08-28T00:00:00+00:00",
    )


def _hand_lease_to_sol(acceptance: Acceptance, issue_id: str, sha: str) -> None:
    """Re-take Sol custody of the issue's EXISTING lease for a successor
    submission at ``sha`` (what candidate submit does on the live lease)."""

    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = 'sol', "
            "submitted_candidate_sha = ? WHERE issue_id = ?",
            (sha, issue_id),
        )


def _lease_writer(acceptance: Acceptance) -> str:
    return str(
        acceptance.database.execute(
            "SELECT writer_role FROM worktree_leases WHERE issue_id = ?", ("ENG-9",)
        ).fetchone()["writer_role"]
    )


@pytest.mark.asyncio
async def test_a_failed_repair_b_escalates_to_the_originating_custody(
    acceptance: Acceptance,
) -> None:
    # Reviewer correction efca6e5e packet 3: A fails, reviewer repair B
    # (a ledger-only merge) fails too. Escalating B returns the
    # ORIGINATING issue and writer of A, once.
    outcome = await _merged_then_failed(acceptance)
    b_merge, b_head = "b" * 40, "1b" * 20
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=outcome.merge_sha,
        corrective=_corrective(b_merge, head=b_head, number=15, branch="fix/eng-9-ci"),
    )
    acceptance.ci.results[b_merge] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed again",
        evidence=("job b",),
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    assert [item.merge_sha for item in acceptance.window.failed_items("demo")] == [
        b_merge
    ]
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    assert _lease_writer(acceptance) == "sol"

    with acceptance.database.transaction() as connection:
        record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", b_merge, reason="second failure needs a redesign"
        )

    assert record.review_id == outcome.review_id
    assert record.issue_id == "ENG-9" and record.state == "qa_rejected"
    assert correction.source == "ci_failure"
    # Reviewer correction f8413e18 packet 2: the correction binds the
    # ORIGINATING lane (its branch and reviewed head) so the returned
    # Fable lane can submit an authorized rework, while the concrete
    # failure evidence of the repair merge is preserved.
    assert correction.branch == "feature/eng-9"
    assert correction.reviewed_sha == GOOD
    packet = correction.packets[0]
    assert b_merge in packet.evidence and b_head in packet.evidence
    assert "fix/eng-9-ci" in packet.evidence
    assert _lease_writer(acceptance) == "builder"
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    escalated = _events_of(acceptance, "review.ci_escalated")
    assert len(escalated) == 1
    assert escalated[0]["merge_sha"] == b_merge
    assert escalated[0]["origin_merge_sha"] == outcome.merge_sha
    b_row = acceptance.database.execute(
        "SELECT state, correction_json FROM ci_merge_ledger WHERE merge_sha = ?",
        (b_merge,),
    ).fetchone()
    assert b_row["state"] == "failed"
    assert json.loads(b_row["correction_json"])["kind"] == "escalated_to_origin"

    # The supported hand-off: a FABLE_REWORK_READY candidate from the
    # returned lane is recognized as the authorized rework of this exact
    # failure and closes it at intake; the successor's green merge then
    # settles the original custody once.
    rework_head = "2" * 40
    rework = _rework_manifest(
        _next_event_id(acceptance),
        issue_id="ENG-9",
        branch="feature/eng-9",
        candidate_sha=rework_head,
    )
    stored = acceptance.window.stored_failure("demo")
    assert stored is not None and stored.reviewed_sha == GOOD
    authorized = acceptance.ci_outbox.authorized_rework("demo", rework, stored)
    assert authorized == correction.correction_id
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=stored.reviewed_sha,
        rework=rework,
        correction_id=authorized,
    )
    assert acceptance.window.failed_items("demo") == ()
    assert acceptance.window.reconcile_at_intake("demo").kind == "clear"
    # An UNRELATED later green merge never settles this lineage: only the
    # rework head the binding names does (identity-bound, never rowid).
    unrelated = "e" * 40
    acceptance.window.record_merge(
        _corrective(unrelated, head="7" * 40, number=18, branch="feature/eng-11")
    )
    acceptance.ci.results[unrelated] = CiCheck(outcome="success", reason="green")
    acceptance.window.reconcile_at_intake("demo")
    assert acceptance.service._ci_resolution("demo", outcome.merge_sha) is None
    # Only the authorized rework's OWN approved and merged review, reviewing
    # exactly that head under exactly that event, is the successor.
    _hand_lease_to_sol(acceptance, "ENG-9", rework_head)
    successor = await acceptance.submit("ENG-9", sha=rework_head, pr_number=17)
    assert successor.state == "merged"
    assert successor.review_id == f"review:demo:{rework.event_id}"
    assert acceptance.service._ci_resolution("demo", outcome.merge_sha) is None
    acceptance.ci.results[successor.merge_sha] = CiCheck(
        outcome="success", reason="green"
    )
    acceptance.window.reconcile_at_intake("demo")
    assert (
        acceptance.service._ci_resolution("demo", outcome.merge_sha)
        == successor.merge_sha
    )


@pytest.mark.asyncio
async def test_origin_bound_escalation_rewrites_every_stored_group_to_the_correction(
    acceptance: Acceptance,
) -> None:
    """Correction 804a4112 packet 6: ``bind_failure_to_origin_lane_in``
    must rewrite EVERY stored failure group's ``branch``/``pr_number``/
    ``reviewed_sha`` to the origin lane's own -- not just the delivered
    top-level packets -- so a group that joined LATE (before this
    rebind) and a Builder regroup afterward both keep naming the
    correction's own candidate, never the failed repair merge's."""

    from tests.test_ci_settlement import ScriptedStatusPort

    outcome = await _merged_then_failed(acceptance)
    b_merge, b_head = "b" * 40, "1b" * 20
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=outcome.merge_sha,
        corrective=_corrective(b_merge, head=b_head, number=15, branch="fix/eng-9-ci"),
    )
    # Two required authorities: CircleCI fails right away (one group);
    # GitHub Actions is still running, so the failure stores
    # ``pending_authorities`` instead of a second group yet.
    github = ScriptedStatusPort()
    acceptance.window._github_status = github
    acceptance.window._ci_policy = lambda _project_key: ("circleci", "github_actions")
    acceptance.ci.results[b_merge] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=("job pytest (1) failed tests/test_db.py KeyError",),
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    [pending_item] = acceptance.window.late_failure_candidates("demo")
    assert pending_item.merge_sha == b_merge

    # The pending authority reports its own, DIFFERENT failure late --
    # BEFORE this repair is ever escalated -- so the stored failure
    # becomes a two-group ``failure_groups`` list, both still carrying
    # b_merge's OWN reviewed identity (fix/eng-9-ci @ b_head, PR #15).
    github.results[b_merge] = CiCheck(
        outcome="failure",
        reason="check Lint failure",
        evidence=("check Lint run 99 https://example/actions/runs/99 failure",),
    )
    merged = acceptance.service.reconcile_late_ci_failures("demo")
    assert len(merged) == 1 and merged[0].merge_sha == b_merge
    before_groups = acceptance.window.failure_groups("demo", b_merge)
    assert len(before_groups) == 2
    assert {group["branch"] for group in before_groups} == {"fix/eng-9-ci"}
    assert {group["pr_number"] for group in before_groups} == {15}
    assert {group["reviewed_sha"] for group in before_groups} == {b_head}

    # Escalating b_merge returns the ORIGINATING lane (packet 2's
    # ``to_origin``); packet 6 requires every STORED group to follow.
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", b_merge, reason="second failure needs a redesign"
        )
    assert correction.branch == "feature/eng-9" and correction.reviewed_sha == GOOD
    origin_pr_number = correction.packets[0].pr_number
    assert origin_pr_number != 15

    rebound_groups = acceptance.window.failure_groups("demo", b_merge)
    assert len(rebound_groups) == 2
    for group in rebound_groups:
        assert group["branch"] == "feature/eng-9"
        assert group["pr_number"] == origin_pr_number
        assert group["reviewed_sha"] == GOOD
    # group_key/failure_signature/reproduction -- the group's OWN root
    # cause -- are untouched by the rewrite.
    assert {group["group_key"] for group in rebound_groups} == {
        group["group_key"] for group in before_groups
    }

    # A Builder regroup on this origin-bound correction (merging the two
    # groups) must produce a packet naming the correction's own
    # candidate too -- it is built straight from the stored group dicts.
    group_keys = tuple(str(group["group_key"]) for group in rebound_groups)
    outcome = acceptance.service.regroup_ci_failure(
        "demo",
        b_merge,
        correction_id=correction.correction_id,
        expected_keys=group_keys,
        merge=group_keys,
        reason="one root cause: the fixture loader",
    )
    assert not outcome.replayed
    [regrouped] = acceptance.window.failure_groups("demo", b_merge)
    assert regrouped["branch"] == "feature/eng-9"
    assert regrouped["pr_number"] == origin_pr_number
    assert regrouped["reviewed_sha"] == GOOD


@pytest.mark.asyncio
async def test_restore_escalated_ci_repair_founder_in_resolves_by_event_identity(
    acceptance: Acceptance,
) -> None:
    """INFRA-375 correction (review-contract "identity and revision
    checks"): ``restore_escalated_ci_repair_founder_in`` resolves the
    founder by the ``review.ci_escalated`` EVENT's own identity, never
    by "the newest ``qa_rejected`` row" for the origin merge sha. A
    later, unrelated ``qa_rejected`` review (e.g. a separately rejected
    rework review for a different issue) that happens to share the same
    origin merge sha, and carries a strictly later ``updated_at`` than
    the true founder, must never be picked instead -- the pre-fix
    ``ORDER BY updated_at DESC, rowid DESC LIMIT 1`` would have chosen
    it. The true founder is restored and the unrelated row is left
    completely untouched."""

    outcome = await _merged_then_failed(acceptance)
    b_merge, b_head = "b" * 40, "1b" * 20
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=outcome.merge_sha,
        corrective=_corrective(b_merge, head=b_head, number=15, branch="fix/eng-9-ci"),
    )
    acceptance.ci.results[b_merge] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed again",
        evidence=("job b",),
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    with acceptance.database.transaction() as connection:
        record, _correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", b_merge, reason="second failure needs a redesign"
        )
    assert record.review_id == outcome.review_id
    assert record.state == "qa_rejected"

    # A LATER, unrelated qa_rejected review for a different issue that
    # happens to share the same origin merge sha -- inserted directly,
    # with a strictly later ``updated_at`` than the true founder's own
    # CAS, and no ``review.ci_escalated`` event naming this identity at
    # all.
    later_review_id = "review:demo:evt-later-rework"
    later_stamp = "2026-08-28T12:05:00+00:00"
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at) VALUES (?, 'demo', 'ENG-20', 'evt-later-rework', "
            "?, 'feature/eng-20', 99, ?, 'qa_rejected', ?, "
            "'ci_escalated: unrelated', NULL, ?, ?)",
            (
                later_review_id,
                REPOSITORY,
                "c" * 40,
                outcome.merge_sha,
                later_stamp,
                later_stamp,
            ),
        )

    # INFRA-375 correction 40365d03: the ACTUAL leased checkout is now
    # observed with real git before the recovery writes -- a real
    # observed-HEAD/clean double for the fake, non-git lease path
    # ``_register_lease`` registers, mirroring the existing
    # ``observe_head`` double pattern above; real observation over an
    # actual git worktree is proven separately in
    # ``tests/test_merge_flow.py``.
    lease_path = "/repo/demo-eng-9"
    acceptance.service.observe_head = (
        lambda path, _p=lease_path: GOOD if str(path) == _p else None
    )
    acceptance.service.observe_clean = (
        lambda path, _p=lease_path: True if str(path) == _p else None
    )

    with acceptance.database.transaction() as connection:
        restored = acceptance.service.restore_escalated_ci_repair_founder_in(
            connection,
            "demo",
            failed_merge_sha=b_merge,
            corrective_merge_sha="c" * 40,
            custody_id="custody-event-identity",
        )

    assert restored.review_id == outcome.review_id
    assert restored.state == "merged"
    assert restored.merge_sha == outcome.merge_sha

    # INFRA-375 correction fa0aa94f: the recovery also resolves the
    # exact pending ci_failure correction and returns the exact fable
    # lease escalation left, in the same transaction.
    correction_row = acceptance.database.execute(
        "SELECT state FROM lead_corrections WHERE issue_id = 'ENG-9' "
        "AND source = 'ci_failure' ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    assert correction_row["state"] == "resolved"
    lease_row = acceptance.database.execute(
        "SELECT writer_role FROM worktree_leases WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert lease_row["writer_role"] == "reviewer"

    untouched = acceptance.database.execute(
        "SELECT state, merge_sha, updated_at FROM reviews WHERE review_id = ?",
        (later_review_id,),
    ).fetchone()
    assert untouched["state"] == "qa_rejected"
    assert untouched["merge_sha"] == outcome.merge_sha
    assert untouched["updated_at"] == later_stamp


@pytest.mark.asyncio
async def test_restore_escalated_ci_repair_founder_in_refuses_when_reservation_active(
    acceptance: Acceptance,
) -> None:
    """INFRA-375 correction 40365d03: a DIFFERENT replacement candidate
    durably reserved the exact pending ``ci_failure`` correction
    (``lead_outbox.reserve_correction_binding_in``, the same durable
    compare-and-set a real corrected-candidate submission uses) before
    this escalated recovery ever ran. The recovery must refuse typed
    with zero writes -- the correction, the reservation, the review,
    the issue and the Fable lease are all left exactly as found."""

    outcome = await _merged_then_failed(acceptance)
    b_merge, b_head = "b" * 40, "1b" * 20
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=outcome.merge_sha,
        corrective=_corrective(b_merge, head=b_head, number=15, branch="fix/eng-9-ci"),
    )
    acceptance.ci.results[b_merge] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed again",
        evidence=("job b",),
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    with acceptance.database.transaction() as connection:
        record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", b_merge, reason="second failure needs a redesign"
        )
    assert record.state == "qa_rejected"

    replacement_sha = "9" * 40
    binding = {
        "correctionId": correction.correction_id,
        "reviewedSha": correction.reviewed_sha,
        "payloadSha256": correction.payload_sha256,
        "projectKey": "demo",
        "issueId": correction.issue_id,
        "branch": correction.branch,
        "replacementCandidateSha": replacement_sha,
    }
    with acceptance.database.transaction() as connection:
        reservation = reserve_correction_binding_in(
            connection,
            acceptance.events,
            binding=binding,
            candidate_sha=replacement_sha,
            replacement_event_id="evt-replacement-reservation-eng9",
            now=NOW,
        )
    assert reservation.replayed is False

    before_correction = acceptance.database.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction.correction_id,),
    ).fetchone()
    before_review = acceptance.database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (record.review_id,),
    ).fetchone()
    before_lease = acceptance.database.execute(
        "SELECT writer_role FROM worktree_leases WHERE issue_id = 'ENG-9'"
    ).fetchone()

    for _ in range(2):
        with (
            acceptance.database.transaction() as connection,
            pytest.raises(ValueError, match="is reserved by replacement"),
        ):
            acceptance.service.restore_escalated_ci_repair_founder_in(
                connection,
                "demo",
                failed_merge_sha=b_merge,
                corrective_merge_sha="c" * 40,
                custody_id="custody-reservation-active",
            )

        after_correction = acceptance.database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction.correction_id,),
        ).fetchone()
        after_review = acceptance.database.execute(
            "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
            (record.review_id,),
        ).fetchone()
        after_lease = acceptance.database.execute(
            "SELECT writer_role FROM worktree_leases WHERE issue_id = 'ENG-9'"
        ).fetchone()
        assert tuple(after_correction) == tuple(before_correction)
        assert tuple(after_review) == tuple(before_review)
        assert tuple(after_lease) == tuple(before_lease)

    still_active = active_correction_reservation_in(
        acceptance.database,
        project_key="demo",
        correction_id=correction.correction_id,
    )
    assert still_active is not None
    assert still_active.candidate_sha == replacement_sha


@pytest.mark.asyncio
async def test_restore_escalated_ci_repair_founder_in_refuses_ambiguous_event_matches(
    acceptance: Acceptance,
) -> None:
    """Two DISTINCT reviews whose ``review.ci_escalated`` events both name
    the exact same ``(merge_sha, origin_merge_sha)`` identity is an
    ambiguity the restore refuses on -- zero writes -- rather than
    resolving by picking one."""

    outcome = await _merged_then_failed(acceptance)
    b_merge, b_head = "b" * 40, "1b" * 20
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=outcome.merge_sha,
        corrective=_corrective(b_merge, head=b_head, number=15, branch="fix/eng-9-ci"),
    )
    acceptance.ci.results[b_merge] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed again",
        evidence=("job b",),
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"

    with acceptance.database.transaction() as connection:
        record, _correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", b_merge, reason="second failure needs a redesign"
        )
    assert record.review_id == outcome.review_id

    # A second, distinct review -- also qa_rejected -- with its OWN
    # review.ci_escalated event naming the EXACT SAME (merge_sha,
    # origin_merge_sha) identity: an ambiguity that must never be
    # resolved by picking one.
    ambiguous_review_id = "review:demo:evt-ambiguous"
    stamp = "2026-08-28T12:01:00+00:00"
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at) VALUES (?, 'demo', 'ENG-21', 'evt-ambiguous', "
            "?, 'feature/eng-21', 100, ?, 'qa_rejected', ?, "
            "'ci_escalated: ambiguous', NULL, ?, ?)",
            (
                ambiguous_review_id,
                REPOSITORY,
                "d" * 40,
                outcome.merge_sha,
                stamp,
                stamp,
            ),
        )
        acceptance.events.append(
            connection,
            hermes_orchestrator.reviews.EventInput(
                event_type="review.ci_escalated",
                aggregate_type="review",
                aggregate_id=ambiguous_review_id,
                correlation_id=record.event_id,
                payload={
                    "issue_id": "ENG-21",
                    "merge_sha": b_merge,
                    "origin_merge_sha": outcome.merge_sha,
                    "reviewed_sha": "d" * 40,
                    "reason": "second failure needs a redesign",
                },
            ),
        )

    events_before = _event_count(acceptance)
    with (
        pytest.raises(ValueError, match="more than one review"),
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.restore_escalated_ci_repair_founder_in(
            connection,
            "demo",
            failed_merge_sha=b_merge,
            corrective_merge_sha="c" * 40,
            custody_id="custody-ambiguous",
        )
    assert _event_count(acceptance) == events_before
    still_qa_rejected = acceptance.database.execute(
        "SELECT state FROM reviews WHERE review_id IN (?, ?)",
        (outcome.review_id, ambiguous_review_id),
    ).fetchall()
    assert {row["state"] for row in still_qa_rejected} == {"qa_rejected"}


@pytest.mark.asyncio
async def test_an_ordinary_failed_successor_escalates_to_its_own_owner(
    acceptance: Acceptance,
) -> None:
    # Reviewer correction f8413e18 packet 2: A (ENG-9) fails; an
    # UNRELATED ordinary successor B (ENG-10) merges, supersedes A, then
    # fails too. Escalating B returns ENG-10's own review, issue, and
    # writer -- never ENG-9's -- and leaves no custody stranded once the
    # rework lands green.
    outcome = await _merged_then_failed(acceptance)
    other = "5" * 40
    _register_lease(acceptance, issue_id="ENG-10", submitted_candidate_sha=other)
    b_outcome = await acceptance.submit("ENG-10", sha=other, pr_number=15)
    assert b_outcome.state == "merged"
    b_merge = b_outcome.merge_sha
    acceptance.ci.results[b_merge] = CiCheck(
        outcome="failure", reason="workflow build-test failed", evidence=("job b",)
    )
    assert acceptance.window.reconcile_at_intake("demo").kind == "blocked_prior_failure"
    a_row = acceptance.database.execute(
        "SELECT state, correction_json FROM ci_merge_ledger WHERE merge_sha = ?",
        (outcome.merge_sha,),
    ).fetchone()
    assert a_row["state"] == "corrected"
    assert json.loads(a_row["correction_json"])["kind"] == "successful_successor"
    eng9_before = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )

    with acceptance.database.transaction() as connection:
        record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", b_merge, reason="B is judgment-bearing"
        )

    assert record.review_id == b_outcome.review_id and record.issue_id == "ENG-10"
    assert correction.issue_id == "ENG-10"
    assert correction.branch == "feature/eng-10" and correction.reviewed_sha == other
    assert acceptance.queue.get("ENG-10").state is IssueState.IN_DEVELOPMENT
    assert (
        acceptance.database.execute(
            "SELECT writer_role FROM worktree_leases WHERE issue_id = ?", ("ENG-10",)
        ).fetchone()["writer_role"]
        == "builder"
    )
    # ENG-9 is untouched: same review row, still Done, no correction.
    eng9_after = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )
    assert eng9_after == eng9_before
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    assert (
        acceptance.database.scalar(
            "SELECT count(*) FROM lead_corrections WHERE issue_id = 'ENG-9'"
        )
        == 0
    )
    # ENG-10's authorized rework closes B with an identity-bound link to
    # its rework head; when THAT head merges green, A's custody (which
    # B superseded) settles under it. A bare later green merge does not.
    rework_head = "6" * 40
    rework = _rework_manifest(
        _next_event_id(acceptance),
        issue_id="ENG-10",
        branch="feature/eng-10",
        candidate_sha=rework_head,
    )
    stored = acceptance.window.stored_failure("demo")
    assert stored is not None and stored.reviewed_sha == other
    authorized = acceptance.ci_outbox.authorized_rework("demo", rework, stored)
    assert authorized == correction.correction_id
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=other,
        rework=rework,
        correction_id=authorized,
    )
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    _hand_lease_to_sol(acceptance, "ENG-10", rework_head)
    successor = await acceptance.submit("ENG-10", sha=rework_head, pr_number=16)
    assert successor.state == "merged"
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    acceptance.ci.results[successor.merge_sha] = CiCheck(
        outcome="success", reason="green"
    )
    acceptance.window.reconcile_at_intake("demo")
    report = acceptance.service.settle_ci_outcomes_report("demo")
    assert outcome.review_id in report.settled
    assert _lease_writer(acceptance) == "builder"


@pytest.mark.asyncio
async def test_a_historical_green_merge_of_the_rework_head_never_settles_retained_custody(  # noqa: E501
    acceptance: Acceptance,
) -> None:
    # Reviewer correction 40f95f31: a green merge of the SAME head recorded
    # BEFORE the failure is not the authorized rework's successor. Admitting
    # the rework (closing the failure) without approving/merging it leaves
    # the original custody with Sol: no receipt, no marker. Only the
    # rework's own approved and merged review settles it, once.
    rework_head = "2" * 40
    historical = "f" * 40
    _wire_terminal_outcomes(acceptance)
    _circleci_policy(acceptance)
    _assign(acceptance, issue_id="ENG-9")
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9")
    acceptance.ci_outbox = _wire_real_lead_outbox(acceptance)
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    # A historical GREEN merge of the very head the rework will later reuse,
    # recorded and resolved BEFORE the original fails.
    acceptance.window.record_merge(
        _corrective(
            historical, head=rework_head, number=13, branch="feature/eng-9"
        )
    )
    acceptance.ci.results[historical] = CiCheck(outcome="success", reason="green")
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed", evidence=("job a",)
    )
    decision = acceptance.window.reconcile_at_intake("demo")
    assert decision.kind == "blocked_prior_failure"
    stored = acceptance.window.stored_failure("demo")
    assert stored is not None and stored.reviewed_sha == GOOD
    rework = _rework_manifest(
        _next_event_id(acceptance),
        issue_id="ENG-9",
        branch="feature/eng-9",
        candidate_sha=rework_head,
    )
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="needs a redesign"
        )
    stored = acceptance.window.stored_failure("demo")
    authorized = acceptance.ci_outbox.authorized_rework("demo", rework, stored)
    assert authorized == correction.correction_id
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=stored.reviewed_sha,
        rework=rework,
        correction_id=authorized,
    )
    lineage = acceptance.window.resolve_lineage("demo", outcome.merge_sha)
    assert lineage.terminal_state == "corrected"
    assert acceptance.service._ci_resolution("demo", outcome.merge_sha) is None
    # The escalation itself returned the writer; re-take Sol custody of the
    # rework head as the successor submission will, then prove nothing
    # settles it before that successor merges.
    events_before = _event_count(acceptance)
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    assert await acceptance.service.reconcile_merged_leases("demo") == ()
    assert _event_count(acceptance) == events_before
    assert _events_of(acceptance, "review.ci_settled") == []

    _hand_lease_to_sol(acceptance, "ENG-9", rework_head)
    successor = await acceptance.submit("ENG-9", sha=rework_head, pr_number=17)
    assert successor.state == "merged"
    assert successor.merge_sha != historical
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    acceptance.ci.results[successor.merge_sha] = CiCheck(
        outcome="success", reason="green"
    )
    acceptance.window.reconcile_at_intake("demo")

    report = acceptance.service.settle_ci_outcomes_report("demo")

    # The successor settles under ITSELF (its own custody), and the original
    # lineage resolves under the successor merge, never the historical one.
    assert successor.review_id in report.settled
    assert (
        acceptance.service._ci_resolution("demo", outcome.merge_sha)
        == successor.merge_sha
    )
    for event in _events_of(acceptance, "review.ci_settled"):
        assert event["resolved_merge_sha"] != historical


@pytest.mark.asyncio
async def test_a_failed_b_failed_c_green_settles_the_original_custody_once(
    acceptance: Acceptance,
) -> None:
    # Reviewer correction efca6e5e packet 3: A -> B (repair, failed) -> C
    # (repair of B, green). The original custody settles exactly once
    # under the proven terminal; no unresolved ownership, no false clear.
    outcome = await _merged_then_failed(acceptance)
    b_merge, c_merge = "b" * 40, "c" * 40
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=outcome.merge_sha,
        corrective=_corrective(
            b_merge, head="1b" * 20, number=15, branch="fix/eng-9-ci"
        ),
    )
    acceptance.ci.results[b_merge] = CiCheck(
        outcome="failure", reason="still failing", evidence=("job b",)
    )
    acceptance.window.reconcile_at_intake("demo")
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=b_merge,
        corrective=_corrective(
            c_merge, head="1c" * 20, number=16, branch="fix/eng-9-ci-2"
        ),
    )
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    acceptance.ci.results[c_merge] = CiCheck(outcome="success", reason="green")
    decision = acceptance.window.reconcile_at_intake("demo")
    assert decision.kind == "clear" and c_merge in decision.resolved
    lineage = acceptance.window.resolve_lineage("demo", outcome.merge_sha)
    assert (lineage.terminal, lineage.terminal_state) == (c_merge, "resolved")

    report = acceptance.service.settle_ci_outcomes_report("demo")

    assert report.settled == (outcome.review_id,) and report.blocked == ()
    assert _lease_writer(acceptance) == "builder"
    assert len(_settled_rows(acceptance)) == 1
    settled = _events_of(acceptance, "review.ci_settled")
    assert settled == [
        {
            "issue_id": "ENG-9",
            "merge_sha": outcome.merge_sha,
            "reviewed_sha": GOOD,
            "resolved_merge_sha": c_merge,
        }
    ]
    assert acceptance.window.failed_items("demo") == ()
    assert acceptance.window.unresolved_items("demo") == ()
    events_before = _event_count(acceptance)
    assert acceptance.service.settle_ci_outcomes_report("demo").settled == ()
    assert await acceptance.service.reconcile_merged_leases("demo") == ()
    assert _event_count(acceptance) == events_before


@pytest.mark.asyncio
async def test_an_ordinary_successful_successor_settles_the_original_custody(
    acceptance: Acceptance,
) -> None:
    # Reviewer correction efca6e5e packet 3: a failed original A is
    # superseded by an ordinary successful successor B on the integration
    # branch (the window's existing successful_successor binding). A's
    # original custody settles under the proven successor.
    outcome = await _merged_then_failed(acceptance)
    b_merge = "b" * 40
    acceptance.window.record_merge(
        _corrective(b_merge, head="1b" * 20, number=21, branch="feature/eng-10")
    )
    acceptance.ci.results[b_merge] = CiCheck(outcome="success", reason="green")
    decision = acceptance.window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    a_row = acceptance.database.execute(
        "SELECT state, correction_json FROM ci_merge_ledger WHERE merge_sha = ?",
        (outcome.merge_sha,),
    ).fetchone()
    assert a_row["state"] == "corrected"
    assert json.loads(a_row["correction_json"])["kind"] == "successful_successor"

    report = acceptance.service.settle_ci_outcomes_report("demo")

    assert report.settled == (outcome.review_id,) and report.blocked == ()
    assert _lease_writer(acceptance) == "builder"
    assert len(_settled_rows(acceptance)) == 1
    ci_settled = _events_of(acceptance, "review.ci_settled")
    assert ci_settled[0]["resolved_merge_sha"] == b_merge
    assert acceptance.window.failed_items("demo") == ()


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_refuses_with_no_merged_review(
    acceptance: Acceptance,
) -> None:
    """A stored, valid CircleCI failure packet exists, but no ``reviews``
    row in state 'merged' carries this merge sha -- refused, zero
    writes."""

    _circleci_policy(acceptance)
    _wire_real_lead_outbox(acceptance)
    merge_sha = merge_sha_for(GOOD)
    acceptance.window.record_merge(
        ProvenMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=14,
            candidate_sha=GOOD,
            candidate_branch="feature/eng-9",
            merge_sha=merge_sha,
            integration_branch="main",
            relation="reviewed_tree_equivalent",
        )
    )
    acceptance.ci.results[merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    assert (
        acceptance.window.reconcile_at_intake("demo").kind
        == "blocked_prior_failure"
    )

    events_before = _event_count(acceptance)

    with (
        pytest.raises(ValueError, match="no merged review found"),
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", merge_sha, reason="x"
        )

    assert _event_count(acceptance) == events_before
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections") == 0
    )


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_refuses_after_the_origin_is_already_corrected(
    acceptance: Acceptance,
) -> None:
    """INFRA-375 (Sol correction 0ceb8633, review-contract "stale input",
    repair-first ordering): the ordinary ``ci-repair-merged`` failed_wake
    path already CASed the origin 'failed' -> 'corrected' through a
    landed corrective. A LATE ``ci-repair-escalate`` for the SAME merge
    sha must now refuse, zero writes -- the exact durable ledger-state
    guard this correction adds, independent of the wake's own state."""

    outcome = await _merged_then_failed(acceptance)
    packet = acceptance.window.failure_packet("demo", outcome.merge_sha)
    assert packet is not None
    acceptance.merger.register_ci_repair(
        "demo",
        merge_sha=outcome.merge_sha,
        repository=REPOSITORY,
        pr_number=14,
        candidate_branch="feature/eng-9",
        candidate_sha=GOOD,
        packet=packet,
    )
    corrective_sha, corrective_head = "c" * 40, "1c" * 20
    with acceptance.database.transaction() as connection:
        acceptance.window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=outcome.merge_sha,
            corrective=_corrective(
                corrective_sha, head=corrective_head, number=15,
                branch="fix/eng-9-ci",
            ),
        )
        assert acceptance.merger.mark_ci_repair_repaired_in(
            connection, "demo", outcome.merge_sha,
            corrective_merge_sha=corrective_sha,
        )
    ledger_before = dict(
        acceptance.database.execute(
            "SELECT * FROM ci_merge_ledger WHERE merge_sha = ?",
            (outcome.merge_sha,),
        ).fetchone()
    )
    assert ledger_before["state"] == "corrected"
    review_before = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,),
        ).fetchone()
    )

    events_before = _event_count(acceptance)
    corrections_before = int(
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections")
    )

    with (
        pytest.raises(CiRepairEscalationRefused, match="not a failed CI item"),
        acceptance.database.transaction() as connection,
    ):
        try:
            acceptance.service.escalate_ci_failure_in(
                connection, "demo", outcome.merge_sha, reason="too late"
            )
        except CiRepairEscalationRefused as error:
            # G2 (INFRA-375 correction 558fe7f6): a terminal ``'corrected'``
            # origin reports its own stable code -- what the CLI's generic
            # exception surfacing (any exception exposing a string
            # ``code``) now relays -- not the bare generic reason every
            # non-failed state raised before this correction.
            assert error.code == CI_REPAIR_ESCALATION_ORIGIN_CORRECTED
            raise

    assert _event_count(acceptance) == events_before
    assert (
        int(acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections"))
        == corrections_before
    )
    ledger_after = dict(
        acceptance.database.execute(
            "SELECT * FROM ci_merge_ledger WHERE merge_sha = ?",
            (outcome.merge_sha,),
        ).fetchone()
    )
    review_after = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,),
        ).fetchone()
    )
    assert ledger_after == ledger_before
    assert review_after == review_before


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_refuses_an_unresolved_origin_with_code(
    acceptance: Acceptance,
) -> None:
    """G2: the originating item was never even proved a failure (still
    ``'unresolved'`` -- CI has not yet reported) -- refused with the
    typed :data:`CI_REPAIR_ESCALATION_ORIGIN_UNRESOLVED` code, zero
    writes."""

    _circleci_policy(acceptance)
    _wire_real_lead_outbox(acceptance)
    merge_sha = merge_sha_for(GOOD)
    acceptance.window.record_merge(
        ProvenMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=14,
            candidate_sha=GOOD,
            candidate_branch="feature/eng-9",
            merge_sha=merge_sha,
            integration_branch="main",
            relation="reviewed_tree_equivalent",
        )
    )
    ledger_row = acceptance.database.execute(
        "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?", (merge_sha,),
    ).fetchone()
    assert ledger_row["state"] == "unresolved"

    events_before = _event_count(acceptance)
    with (
        pytest.raises(CiRepairEscalationRefused) as excinfo,
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", merge_sha, reason="too early"
        )
    assert excinfo.value.code == CI_REPAIR_ESCALATION_ORIGIN_UNRESOLVED
    assert _event_count(acceptance) == events_before
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections") == 0
    )


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_refuses_a_missing_origin_with_code(
    acceptance: Acceptance,
) -> None:
    """G2: ``merge_sha`` names no ``ci_merge_ledger`` row at all -- the
    typed :data:`CI_REPAIR_ESCALATION_ORIGIN_MISSING` code, distinct from
    every reachable recorded state, zero writes."""

    events_before = _event_count(acceptance)
    never_merged_sha = merge_sha_for("z" * 40)
    with (
        pytest.raises(CiRepairEscalationRefused) as excinfo,
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", never_merged_sha, reason="no such merge"
        )
    assert excinfo.value.code == CI_REPAIR_ESCALATION_ORIGIN_MISSING
    assert _event_count(acceptance) == events_before
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections") == 0
    )


@pytest.mark.asyncio
async def test_escalate_ci_failure_in_refuses_a_resolved_origin_with_code(
    acceptance: Acceptance,
) -> None:
    """G2: the originating item's CircleCI outcome ultimately resolved
    successfully (a flaky retry, reconciled at a later intake boundary)
    -- refused with the typed :data:`CI_REPAIR_ESCALATION_ORIGIN_RESOLVED`
    code, zero writes; a resolved origin is terminal and never
    escalatable."""

    _circleci_policy(acceptance)
    _wire_real_lead_outbox(acceptance)
    merge_sha = merge_sha_for(GOOD)
    acceptance.window.record_merge(
        ProvenMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=14,
            candidate_sha=GOOD,
            candidate_branch="feature/eng-9",
            merge_sha=merge_sha,
            integration_branch="main",
            relation="reviewed_tree_equivalent",
        )
    )
    acceptance.ci.results[merge_sha] = CiCheck(outcome="success", reason="green")
    decision = acceptance.window.reconcile_at_intake("demo")
    assert decision.kind == "clear"
    assert merge_sha in decision.resolved
    ledger_row = acceptance.database.execute(
        "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?", (merge_sha,),
    ).fetchone()
    assert ledger_row["state"] == "resolved"

    events_before = _event_count(acceptance)
    with (
        pytest.raises(CiRepairEscalationRefused) as excinfo,
        acceptance.database.transaction() as connection,
    ):
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", merge_sha, reason="already fine"
        )
    assert excinfo.value.code == CI_REPAIR_ESCALATION_ORIGIN_RESOLVED
    assert _event_count(acceptance) == events_before
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM lead_corrections") == 0
    )


@pytest.mark.asyncio
async def test_fable_lineage_survives_a_merged_successors_ci_escalation(
    acceptance: Acceptance,
) -> None:
    original = await _merged_then_failed(acceptance)
    head = "5" * 40
    _register_lease(acceptance, issue_id="ENG-10", submitted_candidate_sha=head)
    current = await acceptance.submit("ENG-10", sha=head, pr_number=15)
    for number, next_head in ((16, "6" * 40), (17, "7" * 40)):
        acceptance.ci.results[current.merge_sha] = CiCheck(
            outcome="failure", reason="needs rework", evidence=("failed job",)
        )
        acceptance.window.reconcile_at_intake("demo")
        with acceptance.database.transaction() as connection:
            acceptance.service.escalate_ci_failure_in(
                connection, "demo", current.merge_sha, reason="requires redesign"
            )
        rework = _rework_manifest(
            _next_event_id(acceptance), issue_id="ENG-10",
            branch="feature/eng-10", candidate_sha=next_head,
        )
        packet = acceptance.window.stored_failure("demo")
        assert packet is not None
        correction_id = acceptance.ci_outbox.authorized_rework("demo", rework, packet)
        assert correction_id is not None
        assert acceptance.window.close_failure_for_rework(
            "demo", failed_candidate_sha=packet.reviewed_sha,
            rework=rework, correction_id=correction_id,
        )
        _hand_lease_to_sol(acceptance, "ENG-10", next_head)
        current = await acceptance.submit("ENG-10", sha=next_head, pr_number=number)
        assert current.state == "merged"
    acceptance.ci.results[current.merge_sha] = CiCheck(
        outcome="success", reason="green"
    )
    acceptance.window.reconcile_at_intake("demo")

    report = acceptance.service.settle_ci_outcomes_report("demo")
    assert original.review_id in report.settled
    assert _lease_writer(acceptance) == "builder"


# -- INFRA-312: reconcile a lease stranded by a reviewer-fix successor ------
#
# The live production incident this correction closes: a bounded Sol
# reviewer fix moves the wake/verdict identity onto a final SHA (recorded
# durably in ``reviewer_fixes``), but a runtime predating this fix -- or a
# crash between the two writes -- can leave the worktree lease still
# sol-owned at the OLDER submitted candidate. The sol -> fable return must
# never simply refuse in that shape when the mapping is durably provable;
# it must reconcile the lease first, in the SAME transaction, and only
# then return it. Absent a provable mapping, the existing refusal is
# byte-for-byte unchanged.


def _dump_lease_row(acceptance: Acceptance, issue_id: str) -> dict[str, object]:
    row = acceptance.database.execute(
        "SELECT * FROM worktree_leases WHERE issue_id = ?", (issue_id,)
    ).fetchone()
    return dict(row)


def _insert_reviewer_fix(
    acceptance: Acceptance,
    *,
    issue_id: str,
    submitted_sha: str,
    final_sha: str,
    branch: str,
    event_id: str,
    state: str = "recorded",
) -> None:
    """Seed a ``reviewer_fixes`` row with REAL manifest proof (INFRA-312,
    Sol correction ddee37b7). ``manifest_json``/``manifest_digest`` must
    round-trip to the exact manifest ``Acceptance.prepare`` already wrote
    to disk at ``acceptance.root / f"{event_id}.json"`` (candidate sha
    ``final_sha``, base ``BASE``, this ``branch``, this ``issue_id``) --
    a permissive placeholder such as ``'{}'``/``'deadbeef'`` no longer
    proves anything and must never be shipped as a fixture again."""

    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=final_sha,
        base_sha=BASE,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )
    manifest_json = json.dumps(manifest_document(manifest))
    manifest_digest = manifest_digest_for(manifest)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_fixes("
            "fix_id, project_key, issue_id, submitted_sha, final_sha, branch, "
            "expected_remote_sha, owner_token, lease_expires_at, event_id, "
            "manifest_json, manifest_digest, message, files_json, changed_lines, "
            "verification_json, state, created_at, updated_at) VALUES "
            "(?, 'demo', ?, ?, ?, ?, ?, 'sol', ?, ?, ?, ?, "
            "'ACCEPT_WITH_REVIEWER_FIX: tidy', '[\"src/app.py\"]', 5, '[]', "
            "?, ?, ?)",
            (
                f"fix-{issue_id.lower()}-{final_sha[:8]}",
                issue_id,
                submitted_sha,
                final_sha,
                branch,
                submitted_sha,
                NOW.isoformat(),
                event_id,
                manifest_json,
                manifest_digest,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


@pytest.mark.asyncio
async def test_stranded_sol_lease_without_a_provable_mapping_refuses_unchanged(
    acceptance: Acceptance,
) -> None:
    """No ``reviewer_fixes`` row (or one that does not exactly prove the
    mapping) leaves the existing refusal byte-for-byte unchanged: the
    review is never recorded, the correction never delivered, and the
    lease is never touched."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9", submitted_candidate_sha=GOOD)
    before = _dump_lease_row(acceptance, "ENG-9")
    review_count_before = int(
        acceptance.database.scalar("SELECT count(*) FROM reviews")
    )

    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    with pytest.raises(ReworkSettlementBlocked):
        await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert _dump_lease_row(acceptance, "ENG-9") == before
    assert (
        int(acceptance.database.scalar("SELECT count(*) FROM reviews"))
        == review_count_before
    )


@pytest.mark.asyncio
async def test_stranded_sol_lease_reconciliation_requires_the_exact_event(
    acceptance: Acceptance,
) -> None:
    """A ``reviewer_fixes`` row naming a DIFFERENT event than the one
    actually being settled proves nothing: the reconciliation must bind
    the exact event, never merely the sha pair."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id="ENG-9", submitted_candidate_sha=GOOD)
    before = _dump_lease_row(acceptance, "ENG-9")

    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    _insert_reviewer_fix(
        acceptance,
        issue_id="ENG-9",
        submitted_sha=GOOD,
        final_sha=THIRD,
        branch=branch,
        event_id="evt-does-not-exist",
    )
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    with pytest.raises(ReworkSettlementBlocked):
        await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert _dump_lease_row(acceptance, "ENG-9") == before


@pytest.mark.asyncio
async def test_stranded_sol_lease_reconciliation_advances_then_returns(
    acceptance: Acceptance,
) -> None:
    """The full success shape: a proven ``reviewer_fixes`` mapping plus
    the matching ``wake_deliveries`` row advances the lease's recorded
    submitted candidate from GOOD to THIRD, in the SAME transaction that
    then returns the writer to fable -- never observed sol-owned at the
    stale sha in between."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root the
    # stranded lease's reviewer-fix mapping proof reads the immutable
    # successor manifest from (the same root ``Acceptance.prepare``
    # already writes to), and a real observed-HEAD double for the
    # fake, non-git lease path ``_register_lease`` registers -- real
    # HEAD observation over an actual git worktree is proven separately
    # in ``tests/test_worktrees.py``.
    acceptance.service.manifest_root = acceptance.root
    lease_path = "/repo/demo-eng-9"
    acceptance.service.observe_head = (
        lambda path, _p=lease_path: THIRD if str(path) == _p else None
    )
    # The wake ``acceptance.prepare`` registers binds the channel
    # ``stored_channel`` seeded -- thread ``thr_stored``, generation 1 --
    # so the lease's writer ref must compose to that exact identity for
    # the C02 writer-identity proof to hold.
    _register_lease(
        acceptance,
        issue_id="ENG-9",
        writer_ref="thr_stored:1",
        submitted_candidate_sha=GOOD,
    )

    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    _insert_reviewer_fix(
        acceptance,
        issue_id="ENG-9",
        submitted_sha=GOOD,
        final_sha=THIRD,
        branch=branch,
        event_id=event.event_id,
    )
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    outcome = await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert outcome.state == "corrections_required"
    lease = _dump_lease_row(acceptance, "ENG-9")
    assert lease["writer_role"] == "builder"
    assert lease["submitted_candidate_sha"] == THIRD
    advanced = acceptance.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'worktree.submitted_candidate_advanced'"
    ).fetchall()
    assert len(advanced) == 1
    payload = json.loads(advanced[0]["payload_json"])
    assert payload["from_submitted_candidate_sha"] == GOOD
    assert payload["to_submitted_candidate_sha"] == THIRD
    transferred = acceptance.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'worktree.writer_transferred' ORDER BY sequence"
    ).fetchall()
    assert len(transferred) == 1
    transfer_payload = json.loads(transferred[0]["payload_json"])
    assert transfer_payload["submitted_candidate_sha"] == THIRD


@pytest.mark.asyncio
async def test_stranded_sol_lease_reconciliation_refuses_a_mismatched_wake_digest(
    acceptance: Acceptance,
) -> None:
    """C02 (Sol correction c0ffab87): the stranded proof must validate
    against the successor WAKE's own registered ``manifest_digest``, not
    merely the ``reviewer_fixes`` row's recorded digest. Here the
    ``wake_deliveries`` row's ``manifest_digest`` is changed out from
    under it (registered by ``register_wake`` at admission, then
    corrupted) after registration -- the mapping must no longer be
    provable, and the existing refusal must be byte-for-byte unchanged:
    the lease stays stranded, no review is recorded."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    acceptance.service.manifest_root = acceptance.root
    lease_path = "/repo/demo-eng-9"
    acceptance.service.observe_head = (
        lambda path, _p=lease_path: THIRD if str(path) == _p else None
    )
    _register_lease(
        acceptance,
        issue_id="ENG-9",
        writer_ref="thr_stored:1",
        submitted_candidate_sha=GOOD,
    )
    before = _dump_lease_row(acceptance, "ENG-9")
    review_count_before = int(
        acceptance.database.scalar("SELECT count(*) FROM reviews")
    )

    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    _insert_reviewer_fix(
        acceptance,
        issue_id="ENG-9",
        submitted_sha=GOOD,
        final_sha=THIRD,
        branch=branch,
        event_id=event.event_id,
    )
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    # The wake's OWN registered digest -- set by ``register_wake`` at
    # admission, and just read cleanly by ``admit`` above -- is now
    # changed out from under it, even though it still names the same
    # manifest file at the same identity. The ``reviewer_fixes`` row's
    # recorded digest is left untouched. This happens AFTER admission
    # so the corruption exercises only the stranded-lease mapping
    # proof, never the (unrelated) admission gate.
    with acceptance.database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE wake_deliveries SET manifest_digest = ? "
            "WHERE project_key = 'demo' AND event_id = ?",
            ("0" * 64, event.event_id),
        )
        assert cursor.rowcount == 1
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    with pytest.raises(ReworkSettlementBlocked):
        await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert _dump_lease_row(acceptance, "ENG-9") == before
    assert (
        int(acceptance.database.scalar("SELECT count(*) FROM reviews"))
        == review_count_before
    )


@pytest.mark.asyncio
async def test_stranded_sol_lease_reconciliation_accepts_a_manifest_at_new_inode(
    acceptance: Acceptance,
) -> None:
    """INFRA-411: BYTE-IDENTICAL manifest content republished at a new
    inode IS the manifest the Reviewer judged -- it is what restoring or
    relocating the state directory produces -- so the C02 stranded proof
    (Sol correction c0ffab87) must still hold on the wake's registered
    CONTENT DIGEST alone, with no operator action. A CONTENT change is
    still refused, one test above."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    acceptance.service.manifest_root = acceptance.root
    lease_path = "/repo/demo-eng-9"
    acceptance.service.observe_head = (
        lambda path, _p=lease_path: THIRD if str(path) == _p else None
    )
    _register_lease(
        acceptance,
        issue_id="ENG-9",
        writer_ref="thr_stored:1",
        submitted_candidate_sha=GOOD,
    )
    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    _insert_reviewer_fix(
        acceptance,
        issue_id="ENG-9",
        submitted_sha=GOOD,
        final_sha=THIRD,
        branch=branch,
        event_id=event.event_id,
    )
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    # Republish the manifest with BYTE-IDENTICAL content at a NEW inode
    # -- unlink then rewrite, which every filesystem this suite runs on
    # allocates a fresh inode for -- while the wake's registered stat
    # columns (set by ``register_wake`` at admission, and just read
    # cleanly by ``admit`` above) are left exactly as they were.
    manifest_path = acceptance.root / f"{event.event_id}.json"
    original_bytes = manifest_path.read_bytes()
    manifest_path.chmod(0o600)
    manifest_path.unlink()
    manifest_path.write_bytes(original_bytes)
    manifest_path.chmod(0o444)
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    outcome = await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert outcome.state == "corrections_required"
    lease = _dump_lease_row(acceptance, "ENG-9")
    assert lease["writer_role"] == "builder"
    assert lease["submitted_candidate_sha"] == THIRD


@pytest.mark.asyncio
async def test_stranded_sol_lease_reconciliation_refuses_a_foreign_writer_identity(
    acceptance: Acceptance,
) -> None:
    """C02 (Sol correction ddee37b7): the lease's ``writer_ref`` must
    compose from the successor wake's OWN ``thread_id``/``generation``
    -- never merely echo whatever the lease itself happens to record. A
    lease sol-owned under a foreign task/generation, even with an
    otherwise perfectly valid ``reviewer_fixes`` mapping, proves nothing
    and leaves the existing refusal byte-for-byte unchanged."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    acceptance.service.manifest_root = acceptance.root
    lease_path = "/repo/demo-eng-9"
    acceptance.service.observe_head = (
        lambda path, _p=lease_path: THIRD if str(path) == _p else None
    )
    # A FOREIGN writer identity -- not the "thr_stored:1" the wake's own
    # channel binding will compose.
    _register_lease(
        acceptance,
        issue_id="ENG-9",
        writer_ref="foreign-task:99",
        submitted_candidate_sha=GOOD,
    )
    before = _dump_lease_row(acceptance, "ENG-9")

    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    _insert_reviewer_fix(
        acceptance,
        issue_id="ENG-9",
        submitted_sha=GOOD,
        final_sha=THIRD,
        branch=branch,
        event_id=event.event_id,
    )
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    with pytest.raises(ReworkSettlementBlocked):
        await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert _dump_lease_row(acceptance, "ENG-9") == before


@pytest.mark.asyncio
async def test_stranded_sol_lease_reconciliation_refuses_a_placeholder_manifest(
    acceptance: Acceptance,
) -> None:
    """C03 (Sol correction ddee37b7): a ``reviewer_fixes`` row whose
    ``manifest_json``/``manifest_digest`` are a permissive placeholder
    (``'{}'``/``'deadbeef'``) -- never a real manifest -- proves nothing,
    even though every other field (submitted/final sha, event, branch)
    is exactly right. This is the exact shipped-fixture shape this
    correction closes: settlement must fail closed, never trust an
    unproven digest."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    acceptance.service.manifest_root = acceptance.root
    lease_path = "/repo/demo-eng-9"
    acceptance.service.observe_head = (
        lambda path, _p=lease_path: THIRD if str(path) == _p else None
    )
    _register_lease(
        acceptance,
        issue_id="ENG-9",
        writer_ref="thr_stored:1",
        submitted_candidate_sha=GOOD,
    )
    before = _dump_lease_row(acceptance, "ENG-9")

    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_fixes("
            "fix_id, project_key, issue_id, submitted_sha, final_sha, branch, "
            "expected_remote_sha, owner_token, lease_expires_at, event_id, "
            "manifest_json, manifest_digest, message, files_json, changed_lines, "
            "verification_json, state, created_at, updated_at) VALUES "
            "('fix-eng-9-placeholder', 'demo', 'ENG-9', ?, ?, ?, ?, 'sol', ?, ?, "
            "'{}', 'deadbeef', 'ACCEPT_WITH_REVIEWER_FIX: tidy', "
            "'[\"src/app.py\"]', 5, '[]', 'recorded', ?, ?)",
            (
                GOOD,
                THIRD,
                branch,
                GOOD,
                NOW.isoformat(),
                event.event_id,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    with pytest.raises(ReworkSettlementBlocked):
        await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert _dump_lease_row(acceptance, "ENG-9") == before


@pytest.mark.asyncio
async def test_stranded_sol_lease_reconciliation_refuses_a_wake_branch_mismatch(
    acceptance: Acceptance,
) -> None:
    """C04 (Sol correction ddee37b7): the successor wake's OWN recorded
    branch must equal the lease's branch too -- not just the recorded
    fix's. A wake row whose branch was left/rewritten to something else
    proves nothing, even with an otherwise perfectly valid mapping."""

    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    acceptance.service.manifest_root = acceptance.root
    lease_path = "/repo/demo-eng-9"
    acceptance.service.observe_head = (
        lambda path, _p=lease_path: THIRD if str(path) == _p else None
    )
    _register_lease(
        acceptance,
        issue_id="ENG-9",
        writer_ref="thr_stored:1",
        submitted_candidate_sha=GOOD,
    )
    before = _dump_lease_row(acceptance, "ENG-9")

    event, branch, pr_number = acceptance.prepare("ENG-9", THIRD, pr_number=14)
    _insert_reviewer_fix(
        acceptance,
        issue_id="ENG-9",
        submitted_sha=GOOD,
        final_sha=THIRD,
        branch=branch,
        event_id=event.event_id,
    )
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    # Corrupt the wake row's OWN recorded branch away from the lease's,
    # AFTER admission -- so only the later stranded-reconciliation proof
    # (not the unrelated admit CAS) is exercised by the corruption.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET branch = ? WHERE event_id = ?",
            ("feature/foreign-branch", event.event_id),
        )
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=THIRD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": THIRD,
        "packets": [
            {
                "severity": "Important",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": THIRD,
                "evidence": "no regression test for the stale replay",
                "acceptance_criterion": "replay is covered",
                "required_correction": "add the regression test",
                "required_tests": ["test_stale_replay"],
            }
        ],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )

    with pytest.raises(ReworkSettlementBlocked):
        await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert _dump_lease_row(acceptance, "ENG-9") == before


# --- INFRA-293: no review, approval, or settlement for a partial candidate


@pytest.mark.asyncio
async def test_complete_review_refuses_a_candidate_with_partial_implementer_provenance(
    acceptance: Acceptance,
) -> None:
    """The INFRA-276 shape at the review boundary: the candidate's
    provenance row exists with NULL implementer seat/generation/package.
    Recording ANY verdict for it -- this one would have approved and
    merged -- refuses with the typed ``provenance_partial`` blocker inside
    the persisting transaction, so no review row, no settlement row, no
    merge, and no attribution exist afterwards; the provenance row itself
    is untouched."""

    from hermes_orchestrator.role_packages import (
        PROVENANCE_PARTIAL,
        ProvenanceIncomplete,
    )

    store = RolePackageStore(acceptance.database)
    with acceptance.database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha=GOOD,
            project_key="demo",
            issue_id="ENG-9",
            event_id="evt-provenance-partial",
            software_revision="a1b2c3d",
        )
    before = store.provenance(GOOD, "demo", "ENG-9")

    with pytest.raises(ProvenanceIncomplete) as raised:
        await acceptance.submit("ENG-9", sha=GOOD)

    assert raised.value.reason_code == PROVENANCE_PARTIAL
    assert raised.value.blocker.candidate_sha == GOOD
    assert (
        acceptance.database.scalar(
            "SELECT count(*) FROM reviews WHERE reviewed_sha = ?", (GOOD,)
        )
        == 0
    )
    assert (
        acceptance.database.scalar(
            "SELECT count(*) FROM merge_settlements WHERE candidate_sha = ?", (GOOD,)
        )
        == 0
    )
    assert acceptance.service._role_packages.attribution(GOOD, "demo", "ENG-9") is None
    assert store.provenance(GOOD, "demo", "ENG-9") == before


@pytest.mark.asyncio
async def test_complete_review_still_merges_with_complete_implementer_provenance(
    acceptance: Acceptance,
) -> None:
    """The positive half: the implementer identity complete (merger
    binding still unresolved, as in the accepted partial-attribution case)
    passes the gate and merges exactly as before."""

    store = RolePackageStore(acceptance.database)
    implementer_snapshot = _snapshot("implementer-v1")
    store.bind("cell-1", 1, implementer_snapshot)
    with acceptance.database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha=GOOD,
            project_key="demo",
            issue_id="ENG-9",
            event_id="evt-provenance-3",
            implementer_seat_id="cell-1",
            implementer_generation=1,
            implementer_package_hash=implementer_snapshot.content_hash,
        )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "merged"


@pytest.mark.asyncio
async def test_provenance_turned_partial_after_the_claim_never_merges(
    acceptance: Acceptance,
) -> None:
    """INFRA-293 (Sol fdcbbeb4 C01, the race): the candidate is approved
    and its settlement claimed with complete provenance, and then --
    from a SECOND connection, during the pull-request read that follows
    the claim and precedes the GitHub merge -- its write-once row is
    replaced by a partial one (an out-of-band capture the store itself
    would never produce). The final pre-mutation re-proof under the
    claim refuses: no merge call is made, the review is blocked with the
    typed reason, and the settlement never reaches ``merged``."""

    from hermes_orchestrator.db import Database as _Database

    acceptance.seed_provenance("ENG-9", GOOD)
    original_get = acceptance.settlements.get
    turned: list[str] = []

    def _turn_partial() -> None:
        second = _Database.open(acceptance.root / "state.db")
        try:
            with second.transaction() as connection:
                connection.execute(
                    "UPDATE candidate_provenance SET implementer_seat_id = NULL, "
                    "implementer_generation = NULL, "
                    "implementer_package_hash = NULL, capture_state = 'partial' "
                    "WHERE candidate_sha = ?",
                    (GOOD,),
                )
        finally:
            second.close()

    def _get(review_id: str) -> Any:
        # The merge driver re-reads the settlement under its own claim
        # (state ``merging``) immediately before the pre-mutation
        # re-proof: that is the window a concurrent capture lands in.
        row = original_get(review_id)
        if row is not None and row.state == "merging" and not turned:
            turned.append(GOOD)
            _turn_partial()
        return row

    acceptance.settlements.get = _get  # type: ignore[method-assign]

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert turned == [GOOD]
    assert outcome.state != "merged"
    assert acceptance.github.merge_calls == []
    review_row = acceptance.database.execute(
        "SELECT state, merge_sha, reason FROM reviews WHERE reviewed_sha = ?",
        (GOOD,),
    ).fetchone()
    assert review_row["merge_sha"] is None
    assert review_row["state"] != "merged"
    assert "provenance partial" in str(review_row["reason"])
    settlement_row = acceptance.database.execute(
        "SELECT state, merge_sha FROM merge_settlements WHERE candidate_sha = ?",
        (GOOD,),
    ).fetchone()
    assert settlement_row["merge_sha"] is None
    assert settlement_row["state"] != "merged"


@pytest.mark.asyncio
async def test_merged_review_helper_also_recognizes_an_externally_integrated_review(
    acceptance: Acceptance,
) -> None:
    """INFRA-347: ``_merged_review`` -- and, through it, the post-merge
    projection recovery sweep -- must treat an ``externally_integrated``
    review as terminal exactly like a ``merged`` one. Both readers only
    ever need "the newest review that proved this issue's
    implementation landed", never specifically a PR-shaped merge, so
    this proves the widened reader without going through
    ``reconcile_external_integration`` itself (covered end to end,
    including the real git proofs, in ``tests/test_external_integration.
    py``): a review row is seeded directly in the new state, with its
    after-merge Linear projection journaled but never applied -- exactly
    the durable shape a crash between the settlement transaction and the
    post-commit apply leaves behind -- and ``reconcile_post_merge_
    projections`` must still find and replay it.
    """

    from hermes_orchestrator.domain import AdmissionRequest
    issue_id = "ENG-77"
    try:
        acceptance.queue.get(issue_id)
    except KeyError:
        acceptance.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )

    review_id = f"review:demo:evt-{issue_id.lower()}"
    stamp = NOW.isoformat()
    projection = LinearProjection(status="Done", assignee_alias="operator")
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, merge_sha, reason, "
            "projection_json, created_at, updated_at"
            ") VALUES (?, 'demo', ?, ?, ?, 'feature/eng-77', 0, ?, "
            "'externally_integrated', ?, 'external integration', ?, ?, ?)",
            (
                review_id,
                issue_id,
                f"evt-{issue_id.lower()}",
                REPOSITORY,
                GOOD,
                GOOD,
                projection.model_dump_json(),
                stamp,
                stamp,
            ),
        )
        # The durable pending intent a fresh ``reconcile_external_
        # integration`` call journals inside its own settlement
        # transaction -- never applied here, simulating a crash before
        # the post-commit apply.
        acceptance.service._effects.begin_in(
            connection,
            f"linear:{issue_id}:after-merge:{review_id}",
            target=issue_id,
            request=projection_request(issue_id, projection),
        )

    record = acceptance.service._merged_review(issue_id)
    assert record is not None
    assert record.state == "externally_integrated"
    assert record.review_id == review_id

    replayed = await acceptance.service.reconcile_post_merge_projections("demo")

    assert f"linear:{issue_id}:after-merge:{review_id}" in replayed
    assert acceptance.linear.last_target == (issue_id, "Done", "operator")


# -- INFRA-340 Sol correction 84e37f30, packet 1: ReviewService.
# attest_administrative_condition -- the narrow, explicit, operator-
# authorized bootstrap/attestation route for an existing
# ``corrections_required`` review recorded before the typed
# ``administrative_condition`` reason encoding existed (the exact live
# INFRA-347 production shape: ``reason`` is legacy ``NULL``, not the
# typed marker ``github_administrative_reproof`` requires to ever adopt
# a fresh attempt). --------------------------------------------------


def _corrections_required_review_id(
    acceptance: Acceptance, issue_id: str, reviewed_sha: str
) -> str:
    row = acceptance.database.execute(
        "SELECT review_id FROM reviews WHERE issue_id = ? AND reviewed_sha = ? "
        "AND state = 'corrections_required'",
        (issue_id, reviewed_sha),
    ).fetchone()
    assert row is not None
    return str(row["review_id"])


@pytest.mark.asyncio
async def test_attest_administrative_condition_sets_the_typed_marker(
    acceptance: Acceptance,
) -> None:
    """The exact legacy production shape: a completed wake plus a
    ``corrections_required`` review whose ``reason`` is legacy ``NULL``
    (recorded before the typed ``administrative_condition`` marker
    existed). The narrow supported attestation sets ONLY ``reason`` to
    the same typed marker the ordinary verdict path would have written
    -- :func:`~hermes_orchestrator.verdicts.
    administrative_condition_reason` -- and journals
    ``review.administrative_attested``; every other column, and the
    original correction/provenance history, is untouched."""

    outcome = await acceptance.submit("ENG-9", GOOD, defect=True)
    assert outcome.state == "corrections_required"

    review_id = _corrections_required_review_id(acceptance, "ENG-9", GOOD)
    before = acceptance.database.execute(
        "SELECT state, reason, merge_sha, event_id, pr_number, updated_at "
        "FROM reviews WHERE review_id = ?",
        (review_id,),
    ).fetchone()
    assert before["reason"] is None
    correction_count_before = acceptance.database.scalar(
        "SELECT count(*) FROM lead_corrections"
    )

    record = acceptance.service.attest_administrative_condition(
        project_key="demo",
        issue_id="ENG-9",
        review_id=review_id,
        reviewed_sha=GOOD,
        condition="missing_pull_request",
        reason="PR2/INFRA-347 recovery: no PR existed when this was recorded",
    )

    assert record.state == "corrections_required"
    assert record.reason == "administrative_condition:missing_pull_request"
    assert record.merge_sha == before["merge_sha"]

    after = acceptance.database.execute(
        "SELECT state, reason, merge_sha, event_id, pr_number "
        "FROM reviews WHERE review_id = ?",
        (review_id,),
    ).fetchone()
    assert after["state"] == before["state"]
    assert after["event_id"] == before["event_id"]
    assert after["pr_number"] == before["pr_number"]
    assert after["merge_sha"] == before["merge_sha"]
    assert after["reason"] == "administrative_condition:missing_pull_request"

    # The original correction/provenance history is untouched -- this is
    # a marker attestation, never a rewrite of prior history.
    assert (
        acceptance.database.scalar("SELECT count(*) FROM lead_corrections")
        == correction_count_before
    )

    events = _events_of(acceptance, "review.administrative_attested")
    assert events == [
        {
            "review_id": review_id,
            "issue_id": "ENG-9",
            "reviewed_sha": GOOD,
            "condition": "missing_pull_request",
            "reason": "PR2/INFRA-347 recovery: no PR existed when this was "
            "recorded",
            "actor": "operator",
        }
    ]


@pytest.mark.asyncio
async def test_attest_administrative_condition_is_idempotent_on_replay(
    acceptance: Acceptance,
) -> None:
    """A replayed attestation call -- the SAME review already carrying
    the typed marker -- is a no-op: it never raises, never rewrites the
    row a second time, and never journals a second
    ``review.administrative_attested`` event."""

    await acceptance.submit("ENG-9", GOOD, defect=True)
    review_id = _corrections_required_review_id(acceptance, "ENG-9", GOOD)

    first = acceptance.service.attest_administrative_condition(
        project_key="demo",
        issue_id="ENG-9",
        review_id=review_id,
        reviewed_sha=GOOD,
        condition="missing_pull_request",
        reason="first attestation",
    )
    assert first.reason == "administrative_condition:missing_pull_request"

    second = acceptance.service.attest_administrative_condition(
        project_key="demo",
        issue_id="ENG-9",
        review_id=review_id,
        reviewed_sha=GOOD,
        condition="missing_pull_request",
        reason="replayed attestation",
    )
    assert second.reason == "administrative_condition:missing_pull_request"
    assert second.state == first.state

    events = _events_of(acceptance, "review.administrative_attested")
    assert len(events) == 1
    # The FIRST call's operator reason is the one durably journaled --
    # the replay's own (different) reason text writes nothing new.
    assert events[0]["reason"] == "first attestation"


@pytest.mark.asyncio
async def test_attest_administrative_condition_refuses_a_mismatched_identity(
    acceptance: Acceptance,
) -> None:
    """Any one field of the identity -- project, issue, review id, or
    reviewed sha -- failing to match the exact review row refuses with
    zero writes; the row and its reason are left exactly as they were."""

    await acceptance.submit("ENG-9", GOOD, defect=True)
    review_id = _corrections_required_review_id(acceptance, "ENG-9", GOOD)

    for kwargs in (
        {"project_key": "not-demo"},
        {"issue_id": "ENG-999"},
        {"review_id": "review:demo:does-not-exist"},
        {"reviewed_sha": THIRD},
    ):
        arguments = {
            "project_key": "demo",
            "issue_id": "ENG-9",
            "review_id": review_id,
            "reviewed_sha": GOOD,
            "condition": "missing_pull_request",
            "reason": "mismatch probe",
        }
        arguments.update(kwargs)
        with pytest.raises(ValueError):
            acceptance.service.attest_administrative_condition(**arguments)

    row = acceptance.database.execute(
        "SELECT reason FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert row["reason"] is None
    assert _events_of(acceptance, "review.administrative_attested") == []


@pytest.mark.asyncio
async def test_attest_administrative_condition_refuses_a_non_corrections_required_state(
    acceptance: Acceptance,
) -> None:
    """A merged (or any other non-``corrections_required``) review
    refuses -- this is never a route to reopen or reclassify a settled
    review, only to attest a stalled correction's legacy marker."""

    outcome = await acceptance.submit("ENG-9", GOOD, defect=False)
    assert outcome.state == "merged"
    row = acceptance.database.execute(
        "SELECT review_id, reason FROM reviews WHERE issue_id = ? "
        "AND reviewed_sha = ?",
        ("ENG-9", GOOD),
    ).fetchone()
    review_id = str(row["review_id"])
    reason_before = row["reason"]

    with pytest.raises(ValueError):
        acceptance.service.attest_administrative_condition(
            project_key="demo",
            issue_id="ENG-9",
            review_id=review_id,
            reviewed_sha=GOOD,
            condition="missing_pull_request",
            reason="should refuse: not corrections_required",
        )

    after = acceptance.database.execute(
        "SELECT state, reason FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert after["state"] == "merged"
    assert after["reason"] == reason_before
    assert _events_of(acceptance, "review.administrative_attested") == []


@pytest.mark.asyncio
async def test_attest_administrative_condition_refuses_a_substantive_reason(
    acceptance: Acceptance,
) -> None:
    """A review already carrying a genuine, non-administrative reason
    text is never overwritten or reclassified as administrative -- this
    method attests ONLY the narrow legacy-NULL (or already-typed) shape."""

    await acceptance.submit("ENG-9", GOOD, defect=True)
    review_id = _corrections_required_review_id(acceptance, "ENG-9", GOOD)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET reason = ? WHERE review_id = ?",
            ("a genuine reviewer-authored correction reason", review_id),
        )

    with pytest.raises(ValueError):
        acceptance.service.attest_administrative_condition(
            project_key="demo",
            issue_id="ENG-9",
            review_id=review_id,
            reviewed_sha=GOOD,
            condition="missing_pull_request",
            reason="should refuse: substantive reason already present",
        )

    after = acceptance.database.execute(
        "SELECT reason FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert after["reason"] == "a genuine reviewer-authored correction reason"
    assert _events_of(acceptance, "review.administrative_attested") == []


@pytest.mark.asyncio
async def test_attest_administrative_condition_refuses_an_unknown_condition(
    acceptance: Acceptance,
) -> None:
    """An unknown ``condition`` is refused before anything is read or
    written -- never a blanket classification of every NULL reason,
    never inferred from correction prose."""

    await acceptance.submit("ENG-9", GOOD, defect=True)
    review_id = _corrections_required_review_id(acceptance, "ENG-9", GOOD)

    with pytest.raises(ValueError):
        acceptance.service.attest_administrative_condition(
            project_key="demo",
            issue_id="ENG-9",
            review_id=review_id,
            reviewed_sha=GOOD,
            condition="not_a_real_condition",
            reason="should refuse: unknown condition",
        )

    after = acceptance.database.execute(
        "SELECT reason FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert after["reason"] is None
    assert _events_of(acceptance, "review.administrative_attested") == []



# --- INFRA-288: aggregate-PR stacking (ReviewService-level) -----------------


def _admit_directly(
    acceptance: Acceptance,
    *,
    issue_id: str,
    sha: str,
    branch: str,
    event_id: str,
    stack_binding: StackAdmissionBinding | None = None,
) -> AdmittedCandidate:
    """Build an ``AdmittedCandidate`` directly, bypassing
    ``CandidateAdmission``/the intake gate entirely -- this file tests
    ``ReviewService`` methods in isolation, exactly as its other tests
    already call ``record_verdict_in``/``record_verdict`` against a
    manually built candidate rather than driving the full admission
    boundary tested in ``tests/test_review_intake.py`` and
    ``tests/test_stacked_candidates.py``."""

    acceptance.seed_provenance(issue_id, sha)
    try:
        acceptance.queue.get(issue_id)
    except KeyError:
        from hermes_orchestrator.domain import AdmissionRequest

        acceptance.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=sha,
        base_sha=BASE,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )
    return AdmittedCandidate(
        project_key="demo",
        manifest=manifest,
        thread_id="thr_stored",
        generation=1,
        # Sol correction 23a25779 packet 2: the aggregate binding is
        # produced by the intake gate at admission and CARRIED here; the
        # review row persists it verbatim rather than re-deriving stack
        # membership from whichever aggregate row happens to be open.
        stack_binding=stack_binding,
    )


@pytest.mark.asyncio
async def test_record_verdict_marks_pending_stack_state_for_a_stack_member(
    acceptance: Acceptance,
) -> None:
    """Sol correction 23a25779 packet 2: a fresh review CONSUMES the
    binding the intake gate produced at admission -- the exact aggregate
    pull request, its designation revision, and the head it was admitted
    under -- instead of reconstructing membership from mutable state."""

    from tests.integration.test_codex_merge_acceptance import PROJECTS as _PROJECTS
    from tests.test_merge import open_pull

    acceptance.github.full_pulls[14] = open_pull(
        number=14,
        repository=REPOSITORY,
        head_ref="feature/eng-founder",
        head_sha=GOOD,
        base_ref="main",
    )
    founding = _admit_directly(
        acceptance,
        issue_id="ENG-5",
        sha=GOOD,
        branch="feature/eng-founder",
        event_id="evt-founder",
    )
    founding_binding = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-founder", reviewed_sha=GOOD
    )
    founding_verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": "feature/eng-founder",
                "reviewed_sha": GOOD,
                "packets": [],
            }
        ),
        expected=founding_binding,
    ).with_pr_number(14)
    founding_record = await acceptance.service.record_verdict(
        founding, "ENG-5", founding_verdict
    )
    coordinator = AggregatePrCoordinator(
        projects=_PROJECTS,
        github=acceptance.github,
        git=acceptance.git,
        database=acceptance.database,
        now=lambda: NOW,
    )
    designation = coordinator.designate("demo", 14, by="operator")
    assert designation.founding_review_id == founding_record.review_id

    admitted = _admit_directly(
        acceptance,
        issue_id="ENG-20",
        sha=THIRD,
        branch="feature/eng-stacked",
        event_id="evt-stack-20",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=14,
            aggregate_revision=designation.designation_revision,
            aggregate_head_sha=designation.head_sha,
            repository=REPOSITORY,
            branch="feature/eng-founder",
        ),
    )
    binding = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-stacked", reviewed_sha=THIRD
    )
    document = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": "feature/eng-stacked",
        "reviewed_sha": THIRD,
        "packets": [],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(14)
    record = await acceptance.service.record_verdict(admitted, "ENG-20", verdict)
    assert record.state == "approved"
    assert record.stack_state == "pending"
    assert record.aggregate_pr_number == 14
    assert record.aggregate_revision == designation.designation_revision
    # G1 (INFRA-375 correction 558fe7f6 packet 2): an aggregate-designation
    # binding never carries a ``custody_id`` (only a repair-custody target
    # does), so ``record_verdict_in`` persists NULL here, never a
    # fabricated value read from somewhere else.
    assert record.custody_id is None


@pytest.mark.asyncio
async def test_stack_member_approval_never_merges_through_any_resume(
    acceptance: Acceptance,
) -> None:
    """Sol correction 23a25779 packet 1: the fence. ``complete_review``
    records the approval without merging, and EVERY settlement-resume
    entry (``merge_approved``, ``resume_settlements``, ``_drive_merge``)
    refuses to drive it while it is a pending or stacked member."""

    admitted = _admit_directly(
        acceptance,
        issue_id="ENG-20",
        sha=THIRD,
        branch="feature/eng-stacked",
        event_id="evt-stack-20",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=14,
            aggregate_revision=1,
            aggregate_head_sha=GOOD,
            repository=REPOSITORY,
            branch="feature/eng-founder",
        ),
    )
    binding = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-stacked", reviewed_sha=THIRD
    )
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": "feature/eng-stacked",
                "reviewed_sha": THIRD,
                "packets": [],
            }
        ),
        expected=binding,
    ).with_pr_number(14)
    outcome = await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    assert outcome.state == "deferred"
    assert "founding review" in outcome.reason
    assert acceptance.github.merge_calls == []

    review_id = outcome.review_id
    assert (await acceptance.service.merge_approved(review_id)).state == "deferred"
    assert (await acceptance.service._drive_merge(review_id)).state == "deferred"
    for resumed in await acceptance.service.resume_settlements("demo"):
        if resumed.review_id == review_id:
            assert resumed.state == "deferred"
    row = acceptance.database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert row["state"] == "approved"
    assert row["merge_sha"] is None
    assert acceptance.github.merge_calls == []


@pytest.mark.asyncio
async def test_drive_merge_binds_to_the_tracked_combined_head(
    acceptance: Acceptance,
) -> None:
    """Once an aggregate PR is designated for this review's own
    ``(project_key, pr_number)``, the exact-binding check and the merge
    mutation itself target the aggregate row's tracked ``head_sha`` --
    NOT this review's own immutable ``reviewed_sha`` -- so a PR head that
    has moved on to a combined head is still exactly bindable."""

    from tests.integration.test_codex_merge_acceptance import PROJECTS as _PROJECTS
    from tests.test_merge import open_pull

    acceptance.github.full_pulls[14] = open_pull(
        number=14, repository=REPOSITORY, head_ref="feature/eng-9",
        head_sha=GOOD, base_ref="main",
    )
    admitted_a = _admit_directly(
        acceptance, issue_id="ENG-9", sha=GOOD, branch="feature/eng-9", event_id="evt-1"
    )
    binding_a = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-9", reviewed_sha=GOOD
    )
    document_a = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": "feature/eng-9",
        "reviewed_sha": GOOD,
        "packets": [],
    }
    verdict_a = parse_verdict(
        json.dumps(document_a), expected=binding_a
    ).with_pr_number(14)
    outcome = await acceptance.service.record_verdict(admitted_a, "ENG-9", verdict_a)
    assert outcome.state == "approved"
    review_id = outcome.review_id

    coordinator = AggregatePrCoordinator(
        projects=_PROJECTS,
        github=acceptance.github,
        git=acceptance.git,
        database=acceptance.database,
        now=lambda: NOW,
    )
    coordinator.designate("demo", 14, by="operator")

    combined_head = THIRD
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET head_sha = ? "
            "WHERE project_key = 'demo'",
            (combined_head,),
        )
    acceptance.github.full_pulls[14] = open_pull(
        number=14, repository=REPOSITORY, head_ref="feature/eng-9",
        head_sha=combined_head, base_ref="main",
    )
    # Sol correction b0507ba1 packet 1: the founding merge is fenced until
    # the aggregate is explicitly FINALIZED at an exact combined head.
    coordinator.finalize(
        "demo", pr_number=14,
        expected_revision=coordinator.get("demo").revision,
    )
    # INFRA-361 (Sol correction 0d222b2c packet 1): the founding merge is
    # additionally gated on the project's configured exact-head CI
    # obligation for the authorized combined head. ``acceptance.ci`` is
    # the same ``FakeStatusPort`` the merge window reconciles through.
    acceptance.ci.results[combined_head] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    merge_sha = merge_sha_for(combined_head)
    acceptance.github.merge_result = MergeResult(merge_sha, already_merged=False)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(combined_head, merge_sha)] = True

    driven = await acceptance.service._drive_merge(review_id)
    assert driven.state == "merged"
    assert driven.merge_sha == merge_sha
    # The founding review's own ``reviewed_sha`` (GOOD) is untouched --
    # provenance is preserved even though the merge bound to the tracked
    # combined head instead.
    row = acceptance.database.execute(
        "SELECT reviewed_sha, merge_sha FROM reviews WHERE review_id = ?",
        (review_id,),
    ).fetchone()
    assert row["reviewed_sha"] == GOOD
    assert row["merge_sha"] == merge_sha


@pytest.mark.asyncio
async def test_settle_stacked_members_settles_each_members_own_completion_gate(
    acceptance: Acceptance,
) -> None:
    """``settle_stacked_members`` drives every contained ``'stacked'``
    member through the SAME proven-merge tail a direct merge uses,
    without touching the CI window's merge ledger a second time."""

    from tests.integration.test_codex_merge_acceptance import PROJECTS as _PROJECTS
    from tests.test_merge import open_pull

    acceptance.github.full_pulls[14] = open_pull(
        number=14, repository=REPOSITORY, head_ref="feature/eng-9",
        head_sha=GOOD, base_ref="main",
    )
    admitted_a = _admit_directly(
        acceptance, issue_id="ENG-9", sha=GOOD, branch="feature/eng-9", event_id="evt-1"
    )
    binding_a = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-9", reviewed_sha=GOOD
    )
    document_a = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": "feature/eng-9",
        "reviewed_sha": GOOD,
        "packets": [],
    }
    verdict_a = parse_verdict(
        json.dumps(document_a), expected=binding_a
    ).with_pr_number(14)
    outcome = await acceptance.service.record_verdict(admitted_a, "ENG-9", verdict_a)
    assert outcome.state == "approved"

    coordinator = AggregatePrCoordinator(
        projects=_PROJECTS,
        github=acceptance.github,
        git=acceptance.git,
        database=acceptance.database,
        now=lambda: NOW,
    )
    coordinator.designate("demo", 14, by="operator")

    admitted = _admit_directly(
        acceptance,
        issue_id="ENG-20",
        sha=THIRD,
        branch="feature/eng-stacked",
        event_id="evt-stack-20",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=14,
            aggregate_revision=1,
            aggregate_head_sha=GOOD,
            repository=REPOSITORY,
            branch="feature/eng-9",
        ),
    )
    binding = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-stacked", reviewed_sha=THIRD
    )
    document = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": "feature/eng-stacked",
        "reviewed_sha": THIRD,
        "packets": [],
    }
    verdict = parse_verdict(json.dumps(document), expected=binding).with_pr_number(14)
    stacked_record = await acceptance.service.record_verdict(
        admitted, "ENG-20", verdict
    )
    assert stacked_record.stack_state == "pending"

    combined_head = FOURTH
    acceptance.git.ancestor[(THIRD, combined_head)] = True
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, "
            "position, incorporation_kind, state, "
            "stacked_at, updated_at) VALUES ('demo', 14, ?, 'ENG-20', ?, "
            "?, 1, 'ancestor', 'stacked', "
            "'2026-08-28T12:00:00+00:00', '2026-08-28T12:00:00+00:00')",
            (THIRD, stacked_record.review_id, combined_head),
        )
        connection.execute(
            "UPDATE reviews SET stack_state = 'stacked' WHERE review_id = ?",
            (stacked_record.review_id,),
        )
        connection.execute(
            "UPDATE aggregate_pull_requests SET head_sha = ? "
            "WHERE project_key = 'demo'",
            (combined_head,),
        )

    acceptance.github.full_pulls[14] = open_pull(
        number=14, repository=REPOSITORY, head_ref="feature/eng-9",
        head_sha=combined_head, base_ref="main",
    )
    # Sol correction b0507ba1 packet 1: the founding merge is fenced until
    # the aggregate is explicitly FINALIZED at an exact combined head.
    coordinator.finalize(
        "demo", pr_number=14,
        expected_revision=coordinator.get("demo").revision,
    )
    # INFRA-361 (Sol correction 0d222b2c packet 1): the founding merge is
    # additionally gated on the project's configured exact-head CI
    # obligation for the authorized combined head. ``acceptance.ci`` is
    # the same ``FakeStatusPort`` the merge window reconciles through.
    acceptance.ci.results[combined_head] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    merge_sha = merge_sha_for(combined_head)
    acceptance.github.merge_result = MergeResult(merge_sha, already_merged=False)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(combined_head, merge_sha)] = True

    founding_outcome = await acceptance.service.merge_approved(outcome.review_id)
    assert founding_outcome.state == "merged"

    stacked_row = acceptance.database.execute(
        "SELECT state, merge_sha, stack_state FROM reviews WHERE review_id = ?",
        (stacked_record.review_id,),
    ).fetchone()
    assert stacked_row["state"] == "merged"
    assert stacked_row["merge_sha"] == merge_sha
    assert stacked_row["stack_state"] == "integrated"
    issue_ids = {target[0] for target in acceptance.linear.targets}
    assert {"ENG-9", "ENG-20"} <= issue_ids
    member = acceptance.database.execute(
        "SELECT state FROM aggregate_stack_members WHERE project_key = 'demo' "
        "AND pr_number = 14 AND candidate_sha = ?",
        (THIRD,),
    ).fetchone()
    assert member["state"] == "integrated"

    # The aggregate row closed only because every member is terminal.
    aggregate_after = acceptance.database.execute(
        "SELECT state, landed_merge_sha, landed_combined_head_sha, "
        "landed_relation FROM aggregate_pull_requests WHERE "
        "project_key = 'demo'"
    ).fetchone()
    assert aggregate_after["state"] == "closed"
    assert aggregate_after["landed_merge_sha"] == merge_sha
    assert aggregate_after["landed_combined_head_sha"] == combined_head
    assert aggregate_after["landed_relation"] == "combined_head_reachable"

    # Replay: settling again is a no-op, never a duplicate settlement.
    again = await acceptance.service.settle_stacked_members(
        "demo", 14, merge_sha=merge_sha, combined_head_sha=combined_head,
        repository=REPOSITORY, integration_branch="main",
    )
    assert again == ()


@pytest.mark.asyncio
async def test_a_founding_merge_through_merge_approved_lands_through_the_red_run(
    acceptance: Acceptance,
) -> None:
    """INFRA-578 critique: a founding aggregate review (not a repair
    founder) merges the combined head, so a red integration row is
    repaired not only by the founding review's OWN triple but by any of
    its stacked members. Mirrors ``test_aggregate_land.py``'s
    ``test_an_aggregate_whose_member_is_the_fix_lands_through_the_red_run``,
    but drives the founding merge through ``merge_approved``/``_drive_merge``
    (``settle_stacked_members``'s own path) rather than ``aggregate-pr
    land``, with distinct linked identities throughout."""

    from tests.test_merge import open_pull

    pr_number = 21
    acceptance.github.full_pulls[pr_number] = open_pull(
        number=pr_number, repository=REPOSITORY, head_ref="feature/eng-30",
        head_sha=GOOD, base_ref="main",
    )
    admitted_founder = _admit_directly(
        acceptance, issue_id="ENG-30", sha=GOOD, branch="feature/eng-30",
        event_id="evt-30",
    )
    binding_founder = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-30", reviewed_sha=GOOD
    )
    document_founder = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": "feature/eng-30",
        "reviewed_sha": GOOD,
        "packets": [],
    }
    verdict_founder = parse_verdict(
        json.dumps(document_founder), expected=binding_founder
    ).with_pr_number(pr_number)
    founder_outcome = await acceptance.service.record_verdict(
        admitted_founder, "ENG-30", verdict_founder
    )
    assert founder_outcome.state == "approved"

    coordinator = AggregatePrCoordinator(
        projects=PROJECTS, github=acceptance.github, git=acceptance.git,
        database=acceptance.database, now=lambda: NOW,
    )
    coordinator.designate("demo", pr_number, by="operator")

    admitted_member = _admit_directly(
        acceptance,
        issue_id="ENG-31",
        sha=THIRD,
        branch="feature/eng-31",
        event_id="evt-31",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=pr_number,
            aggregate_revision=1,
            aggregate_head_sha=GOOD,
            repository=REPOSITORY,
            branch="feature/eng-30",
        ),
    )
    binding_member = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-31", reviewed_sha=THIRD
    )
    document_member = {
        "verdict": "approved",
        "repository": REPOSITORY,
        "branch": "feature/eng-31",
        "reviewed_sha": THIRD,
        "packets": [],
    }
    verdict_member = parse_verdict(
        json.dumps(document_member), expected=binding_member
    ).with_pr_number(pr_number)
    member_record = await acceptance.service.record_verdict(
        admitted_member, "ENG-31", verdict_member
    )
    assert member_record.stack_state == "pending"

    combined_head = FOURTH
    acceptance.git.ancestor[(THIRD, combined_head)] = True
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, "
            "position, incorporation_kind, state, "
            "stacked_at, updated_at) VALUES ('demo', ?, ?, 'ENG-31', ?, "
            "?, 1, 'ancestor', 'stacked', "
            "'2026-08-28T12:00:00+00:00', '2026-08-28T12:00:00+00:00')",
            (pr_number, THIRD, member_record.review_id, combined_head),
        )
        connection.execute(
            "UPDATE reviews SET stack_state = 'stacked' WHERE review_id = ?",
            (member_record.review_id,),
        )
        connection.execute(
            "UPDATE aggregate_pull_requests SET head_sha = ? "
            "WHERE project_key = 'demo'",
            (combined_head,),
        )
    acceptance.github.full_pulls[pr_number] = open_pull(
        number=pr_number, repository=REPOSITORY, head_ref="feature/eng-30",
        head_sha=combined_head, base_ref="main",
    )
    coordinator.finalize(
        "demo", pr_number=pr_number,
        expected_revision=coordinator.get("demo").revision,
    )
    acceptance.ci.results[combined_head] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    merge_sha = merge_sha_for(combined_head)
    acceptance.github.merge_result = MergeResult(merge_sha, already_merged=False)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(combined_head, merge_sha)] = True

    # The gate is on, and an UNRELATED earlier merge to ``main`` failed
    # its CI: an open red run that would otherwise hold every later
    # merge, including this founding one.
    acceptance.service._projects["demo"] = PROJECTS["demo"].model_copy(
        update={"ci": "circleci", "ci_pre_merge_gate": True}
    )
    correction_id = "ci-correction-eng-31"
    originally_failed_sha = "f5" + "578".ljust(38, "5")
    red_merge_sha = "e5" + "578".ljust(38, "5")
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger (project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, recorded_at, updated_at) "
            "VALUES ('demo', ?, ?, 20, 'main', ?, 'feature/eng-31', 'failed', "
            "'workflow CI failed', ?, ?, ?)",
            (red_merge_sha, REPOSITORY, originally_failed_sha,
             json.dumps({"correction_id": correction_id}),
             NOW.isoformat(), NOW.isoformat()),
        )  # fmt: skip
        # The stacked member's own candidate (THIRD) is the rework that
        # implements this ``ci_failure`` correction: same issue and
        # branch as the failed row, a DIFFERENT candidate sha (the
        # unbound-rework rule ``implements_ci_correction_in`` applies).
        connection.execute(
            "INSERT INTO lead_corrections (correction_id, project_key, "
            "issue_id, source, repository, branch, pr_number, reviewed_sha, "
            "packets_json, state, created_at) VALUES (?, 'demo', 'ENG-31', "
            "'ci_failure', ?, 'feature/eng-31', 20, ?, '[]', 'pending', ?)",
            (correction_id, REPOSITORY, originally_failed_sha, NOW.isoformat()),
        )  # fmt: skip

    founding_outcome = await acceptance.service.merge_approved(
        founder_outcome.review_id
    )

    assert founding_outcome.state == "merged", founding_outcome.reason
    assert founding_outcome.merge_sha == merge_sha
    assert len(acceptance.github.merge_calls) == 1


@pytest.mark.asyncio
async def test_the_aggregate_row_stays_open_while_a_member_is_unproven(
    acceptance: Acceptance,
) -> None:
    """Sol correction 23a25779 packet 4: the designation may close only
    once every non-superseded member is terminally integrated. A member
    whose containment cannot be proven leaves the row 'settling' --
    durable and recoverable -- never closed around residue."""

    from tests.integration.test_codex_merge_acceptance import PROJECTS as _PROJECTS
    from tests.test_merge import open_pull

    acceptance.github.full_pulls[14] = open_pull(
        number=14, repository=REPOSITORY, head_ref="feature/eng-9",
        head_sha=GOOD, base_ref="main",
    )
    founding = _admit_directly(
        acceptance, issue_id="ENG-9", sha=GOOD, branch="feature/eng-9",
        event_id="evt-1",
    )
    founding_verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": "feature/eng-9",
                "reviewed_sha": GOOD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY, branch="feature/eng-9", reviewed_sha=GOOD
        ),
    ).with_pr_number(14)
    founding_record = await acceptance.service.record_verdict(
        founding, "ENG-9", founding_verdict
    )
    coordinator = AggregatePrCoordinator(
        projects=_PROJECTS, github=acceptance.github, git=acceptance.git,
        database=acceptance.database, now=lambda: NOW,
    )
    coordinator.designate("demo", 14, by="operator")

    member_admitted = _admit_directly(
        acceptance, issue_id="ENG-20", sha=THIRD, branch="feature/eng-stacked",
        event_id="evt-stack-20",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=14, aggregate_revision=1, aggregate_head_sha=GOOD,
            repository=REPOSITORY, branch="feature/eng-9",
        ),
    )
    member_record = await acceptance.service.record_verdict(
        member_admitted,
        "ENG-20",
        parse_verdict(
            json.dumps(
                {
                    "verdict": "approved",
                    "repository": REPOSITORY,
                    "branch": "feature/eng-stacked",
                    "reviewed_sha": THIRD,
                    "packets": [],
                }
            ),
            expected=VerdictBinding(
                repository=REPOSITORY, branch="feature/eng-stacked",
                reviewed_sha=THIRD,
            ),
        ).with_pr_number(14),
    )
    combined_head = FOURTH
    # The member's recorded head is NOT proven contained in the landed
    # combined head -- FakeGit answers False for this exact question.
    acceptance.git.ancestor[(THIRD, combined_head)] = False
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, "
            "position, incorporation_kind, state, "
            "stacked_at, updated_at) VALUES ('demo', 14, ?, 'ENG-20', ?, "
            "?, 1, 'ancestor', 'stacked', "
            "'2026-08-28T12:00:00+00:00', '2026-08-28T12:00:00+00:00')",
            (THIRD, member_record.review_id, THIRD),
        )
        connection.execute(
            "UPDATE reviews SET stack_state = 'stacked' WHERE review_id = ?",
            (member_record.review_id,),
        )
        connection.execute(
            "UPDATE aggregate_pull_requests SET head_sha = ? "
            "WHERE project_key = 'demo'",
            (combined_head,),
        )
    acceptance.github.full_pulls[14] = open_pull(
        number=14, repository=REPOSITORY, head_ref="feature/eng-9",
        head_sha=combined_head, base_ref="main",
    )
    # Sol correction b0507ba1 packet 1: the founding merge is fenced until
    # the aggregate is explicitly FINALIZED at an exact combined head.
    coordinator.finalize(
        "demo", pr_number=14,
        expected_revision=coordinator.get("demo").revision,
    )
    # INFRA-361 (Sol correction 0d222b2c packet 1): the founding merge is
    # additionally gated on the project's configured exact-head CI
    # obligation for the authorized combined head. ``acceptance.ci`` is
    # the same ``FakeStatusPort`` the merge window reconciles through.
    acceptance.ci.results[combined_head] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    merge_sha = merge_sha_for(combined_head)
    acceptance.github.merge_result = MergeResult(merge_sha, already_merged=False)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(combined_head, merge_sha)] = True

    assert (
        await acceptance.service.merge_approved(founding_record.review_id)
    ).state == "merged"
    aggregate_after = acceptance.database.execute(
        "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
    ).fetchone()
    assert aggregate_after["state"] == "settling"
    member_after = acceptance.database.execute(
        "SELECT state FROM aggregate_stack_members WHERE candidate_sha = ?",
        (THIRD,),
    ).fetchone()
    assert member_after["state"] == "stacked"

    # The real production recovery entry converges it once the proof holds.
    acceptance.git.ancestor[(THIRD, combined_head)] = True
    await acceptance.service.resume_settlements("demo")
    assert acceptance.database.execute(
        "SELECT state FROM aggregate_pull_requests WHERE project_key = 'demo'"
    ).fetchone()["state"] == "closed"
    assert acceptance.database.execute(
        "SELECT state FROM aggregate_stack_members WHERE candidate_sha = ?",
        (THIRD,),
    ).fetchone()["state"] == "integrated"


@pytest.mark.asyncio
async def test_record_verdict_leaves_stack_state_null_for_an_own_pr_candidate(
    acceptance: Acceptance,
) -> None:
    """A candidate admitted through the ordinary own-PR path carries no
    binding at all, so its review is never a stack member -- byte-for-byte
    the pre-INFRA-288 shape."""

    admitted = _admit_directly(
        acceptance, issue_id="ENG-9", sha=GOOD, branch="feature/eng-9",
        event_id="evt-1",
    )
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": "feature/eng-9",
                "reviewed_sha": GOOD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY, branch="feature/eng-9", reviewed_sha=GOOD
        ),
    ).with_pr_number(14)
    record = await acceptance.service.record_verdict(admitted, "ENG-9", verdict)
    assert record.stack_state is None
    assert record.aggregate_pr_number is None
    assert record.aggregate_revision is None


# -- INFRA-349: settlement-time Linear projection failure ---------------
#
# Production evidence (runtime 681709f5, generation 82, schema 110): PR2
# issue 1ALL-3148's review persisted ``approved`` for candidate
# 7dd725dd... with ``stack_state='pending'``, and the settlement then
# raised ``ValueError: Linear issue has an unknown or ambiguous
# configured status`` out of ``LinearClient._logical_status`` -- the
# issue sits in the One-All team's "Backlog" workflow state
# (61378307-656e-47e9-922d-91224c3e8d84). The exception escaped
# ``record_verdict`` -> ``complete_review`` -> ``submit_review``, so the
# Helper could not tell whether the approval was durable, and no
# durable row said the projection was still owed.

BACKLOG_STATE_ID = "61378307-656e-47e9-922d-91224c3e8d84"


def _approval_effect_rows(acceptance: Acceptance, issue_id: str) -> list[Any]:
    return [
        {
            "effect_id": str(row["effect_id"]),
            "state": str(row["state"]),
            "request": json.loads(str(row["request_json"])),
        }
        for row in acceptance.database.execute(
            "SELECT effect_id, state, request_json FROM external_effects "
            "WHERE effect_id LIKE ? ORDER BY effect_id",
            (f"linear:{issue_id}:review:%",),
        ).fetchall()
    ]


def _count(acceptance: Acceptance, sql: str, parameters: tuple[Any, ...]) -> int:
    return int(acceptance.database.execute(sql, parameters).fetchone()["n"])


def _wire_backlog_linear(acceptance: Acceptance) -> Any:
    """Compose the REAL ``LinearClient`` -- the production projector, not
    a recording double -- over the issue's real Backlog workflow state,
    sharing the service's own ``external_effects`` journal."""

    from hermes_orchestrator.linear import ExternalEffectStore, LinearClient
    from tests.test_linear import RecordingLinearTransport

    transport = RecordingLinearTransport()
    transport.issue(
        status="Backlog",
        state_id=BACKLOG_STATE_ID,
        assignee_id="user-operator",
        revision="backlog-r1",
        # As Linear answered before INFRA-349 extended the selection:
        # no workflow-state type at all, so the source is UNKNOWN.
        state_type=None,
    )
    acceptance.service._linear = LinearClient(
        transport=transport,
        effects=ExternalEffectStore(acceptance.database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    return transport


def _stack_member_approval(acceptance: Acceptance) -> tuple[Any, Any]:
    """An admitted stack member and its approved verdict: the settlement
    fence keeps it short of any merge, so the review stays durably
    ``approved`` -- the exact 1ALL-3148 shape."""

    admitted = _admit_directly(
        acceptance,
        issue_id="ENG-20",
        sha=THIRD,
        branch="feature/eng-stacked",
        event_id="evt-stack-20",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=14,
            aggregate_revision=1,
            aggregate_head_sha=GOOD,
            repository=REPOSITORY,
            branch="feature/eng-founder",
        ),
    )
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": "feature/eng-stacked",
                "reviewed_sha": THIRD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY,
            branch="feature/eng-stacked",
            reviewed_sha=THIRD,
        ),
    ).with_pr_number(14)
    return admitted, verdict


@pytest.mark.asyncio
async def test_backlog_settlement_persists_the_approval_and_owes_the_projection(
    acceptance: Acceptance,
) -> None:
    """Entry point: ``ReviewService.complete_review`` -- the exact call
    ``MergerTurnService.submit_review`` makes for an approved verdict
    (``merger_turns.py``: "an approval crosses the external GitHub/merge
    boundary ... ``complete_review`` persists the verdict").

    The projection failure must not escape it, must not undo the
    approval, and must leave ONE durable, retryable obligation."""

    transport = _wire_backlog_linear(acceptance)
    admitted, verdict = _stack_member_approval(acceptance)

    outcome = await acceptance.service.complete_review(admitted, "ENG-20", verdict)

    # The settlement returned normally: no ValueError escaped, so the
    # caller learns the approval IS durable.
    assert outcome.state == "deferred"
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    assert record.state == "approved"
    assert record.reviewed_sha == THIRD
    assert record.stack_state == "pending"
    assert acceptance.queue.get("ENG-20").state is IssueState.REVIEW
    # The verdict is persisted exactly once.
    assert _count(
        acceptance,
        "SELECT COUNT(*) AS n FROM reviews WHERE issue_id = ?",
        ("ENG-20",),
    ) == 1
    assert _count(
        acceptance,
        "SELECT COUNT(*) AS n FROM events WHERE event_type = 'review.recorded' "
        "AND aggregate_id = ?",
        (record.review_id,),
    ) == 1
    # Nothing external happened: no merge, and only the one Linear READ
    # that raised.
    assert acceptance.github.merge_calls == []
    assert transport.operations == ["Issue"]
    # ... and the failed projection is a durable, exact, pending
    # obligation carrying the target-only request every replayer agrees
    # on. This row is what did NOT exist before INFRA-349:
    # ``LinearClient.project`` raises on its first live read, BEFORE its
    # own ``ExternalEffectStore.begin``, so the intent was lost.
    rows = _approval_effect_rows(acceptance, "ENG-20")
    assert len(rows) == 1
    assert rows[0]["effect_id"] == f"linear:ENG-20:review:{record.review_id}"
    assert rows[0]["state"] == "pending"
    assert rows[0]["request"] == projection_request(
        "ENG-20", LinearProjection(status="Review", assignee_alias="operator")
    )


@pytest.mark.asyncio
async def test_backlog_settlement_replay_duplicates_nothing(
    acceptance: Acceptance,
) -> None:
    """Replay of the identical submission through the same entry point:
    one verdict, one settlement, no merge, no stack incorporation, and
    the same single pending obligation -- adopted, never re-journaled."""

    transport = _wire_backlog_linear(acceptance)
    admitted, verdict = _stack_member_approval(acceptance)

    first = await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    rows_after_first = _approval_effect_rows(acceptance, "ENG-20")

    replay = await acceptance.service.complete_review(admitted, "ENG-20", verdict)

    assert replay.state == first.state
    assert replay.review_id == first.review_id
    assert _count(
        acceptance,
        "SELECT COUNT(*) AS n FROM reviews WHERE issue_id = ?",
        ("ENG-20",),
    ) == 1
    assert _count(
        acceptance,
        "SELECT COUNT(*) AS n FROM events WHERE event_type = 'review.recorded' "
        "AND aggregate_id = ?",
        (first.review_id,),
    ) == 1
    assert _count(
        acceptance,
        "SELECT COUNT(*) AS n FROM merge_settlements WHERE issue_id = ? "
        "AND state != 'merged'",
        ("ENG-20",),
    ) == 1
    assert acceptance.github.merge_calls == []
    assert acceptance.database.execute(
        "SELECT merge_sha, stack_state FROM reviews WHERE review_id = ?",
        (first.review_id,),
    ).fetchone()["merge_sha"] is None
    assert _approval_effect_rows(acceptance, "ENG-20") == rows_after_first
    # Two reads, no write: the replay never crossed the mutation boundary.
    assert transport.operations == ["Issue", "Issue"]


@pytest.mark.asyncio
async def test_backlog_projection_recovers_exactly_once_once_the_mapping_resolves(
    acceptance: Acceptance,
) -> None:
    """Recovery: ``resume_settlements`` -- the one boundary daemon
    startup, every intake boundary and the ``merge-settle`` CLI all
    cross -- drives ``reconcile_returned_projections``, which applies the
    owed projection exactly once as soon as Linear's own workflow-state
    type identifies the source as planning."""

    transport = _wire_backlog_linear(acceptance)
    admitted, verdict = _stack_member_approval(acceptance)
    await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    effect_id = f"linear:ENG-20:review:{record.review_id}"

    # A recovery pass BEFORE the mapping resolves changes nothing: the
    # obligation is reported and stays exactly as found.
    await acceptance.service.resume_settlements("demo")
    assert _approval_effect_rows(acceptance, "ENG-20")[0]["state"] == "pending"
    assert "IssueUpdate" not in transport.operations

    # The mapping resolves: the same ``Issue`` read now carries Linear's
    # own ``WorkflowState.type`` for the Backlog state.
    transport.state_type = "backlog"

    replayed = await acceptance.service.reconcile_returned_projections("demo")

    assert effect_id in replayed
    updates = [
        variables
        for operation, variables in zip(
            transport.operations, transport.variables, strict=True
        )
        if operation == "IssueUpdate"
    ]
    assert updates == [{"id": "linear-eng-9", "input": {"stateId": "state-review"}}]
    rows = _approval_effect_rows(acceptance, "ENG-20")
    assert len(rows) == 1
    assert rows[0]["state"] == "completed"

    # Exactly once: further recovery boundaries re-select nothing and
    # send no second update, and no merge was ever induced.
    await acceptance.service.resume_settlements("demo")
    await acceptance.service.reconcile_returned_projections("demo")
    assert [
        operation for operation in transport.operations if operation == "IssueUpdate"
    ] == ["IssueUpdate"]
    assert _approval_effect_rows(acceptance, "ENG-20")[0]["state"] == "completed"
    assert acceptance.github.merge_calls == []




# -- INFRA-349, Sol correction a08be9ae ---------------------------------
#
# Packet 1: the approval's projection intent is journaled INSIDE the
#   approval transaction, and a bounded backfill converges the shape
#   already persisted before that invariant existed.
# Packet 2: one durable, per-issue EXECUTION CLAIM serializes every
#   Linear projection worker for one issue, and the approval's exact
#   state/ordering is re-validated under that claim, immediately before
#   the mutation.
# Packet 3: an explicit state matrix, keyed by the exact review id
#   encoded in ``linear:<issue>:review:<review>``.


def _effect_row(acceptance: Acceptance, effect_id: str) -> dict[str, Any] | None:
    row = acceptance.database.execute(
        "SELECT effect_id, state, request_json, response_json, claim_owner, "
        "claim_expires_at FROM external_effects WHERE effect_id = ?",
        (effect_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "effect_id": str(row["effect_id"]),
        "state": str(row["state"]),
        "request": json.loads(str(row["request_json"])),
        "response": (
            None
            if row["response_json"] is None
            else json.loads(str(row["response_json"]))
        ),
        "claim_owner": row["claim_owner"],
        "claim_expires_at": row["claim_expires_at"],
    }


def _review_updates(transport: Any) -> list[dict[str, Any]]:
    """Every BACKWARD write this correction forbids: a move to the
    approval's own ``Review`` state."""

    return [
        update
        for update in _issue_updates(transport)
        if update["input"].get("stateId") == "state-review"
    ]


def _issue_updates(transport: Any) -> list[dict[str, Any]]:
    return [
        variables
        for operation, variables in zip(
            transport.operations, transport.variables, strict=True
        )
        if operation == "IssueUpdate"
    ]


def _set_review_state(
    acceptance: Acceptance, review_id: str, state: str, **columns: Any
) -> None:
    assignments = ", ".join(f"{name} = ?" for name in columns)
    clause = f", {assignments}" if assignments else ""
    with acceptance.database.transaction() as connection:
        connection.execute(
            f"UPDATE reviews SET state = ?{clause} WHERE review_id = ?",
            (state, *columns.values(), review_id),
        )


def _seed_later_review(
    acceptance: Acceptance,
    *,
    review_id: str,
    issue_id: str = "ENG-20",
    project_key: str = "demo",
    created_at: str = "2999-01-01T00:00:00+00:00",
    recorded_event: bool = True,
    state: str = "approved",
) -> str:
    """A REAL later ``reviews`` row for this project and issue, with its
    durable ``review.recorded`` event -- the only thing correction
    4f392a0c packet 2 accepts as the identity of a replacing review."""

    from hermes_orchestrator.events import EventInput

    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, branch, "
            "pr_number, reviewed_sha, state, merge_sha, reason, "
            "projection_json, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, 'feature/newer', 14, ?, ?, "
            "NULL, NULL, NULL, ?, ?)",
            (
                review_id,
                project_key,
                issue_id,
                f"evt-{review_id}",
                REPOSITORY,
                FOURTH,
                state,
                created_at,
                created_at,
            ),
        )
        if recorded_event:
            acceptance.events.append(
                connection,
                EventInput(
                    event_type="review.recorded",
                    aggregate_type="review",
                    aggregate_id=review_id,
                    payload={"issue_id": issue_id},
                ),
            )
    return review_id


def _journal_effect(
    acceptance: Acceptance,
    effect_id: str,
    issue_id: str,
    status: str,
    *,
    completed: bool = False,
) -> None:
    """Journal one durable projection intent through the production
    ``ExternalEffectStore`` -- the durable PROOF a later lifecycle target
    exists, exactly as the path that owns it would write it.

    ``completed`` marks an intent whose own worker already applied it, so
    the recovery sweep will not re-drive it."""

    from hermes_orchestrator.linear import ExternalEffectStore

    effects = ExternalEffectStore(acceptance.database)
    effects.begin(
        effect_id,
        target=issue_id,
        request=projection_request(
            issue_id, LinearProjection(status=status, assignee_alias="operator")
        ),
    )
    if completed:
        effects.complete(effect_id, {"completed": True})


@pytest.mark.asyncio
async def test_pre_fix_approved_stack_member_reconstructs_one_exact_intent(
    acceptance: Acceptance,
) -> None:
    """Packet 1, required test 2. The EXACT pre-fix production shape: an
    approved aggregate stack-member review with its recorded settlement
    and NO approval effect at all -- the shape a crash at
    ``ExternalEffectStore.begin`` left behind, and the shape already
    persisted on PR2 before the intent moved into the approval
    transaction.

    The ORDINARY resume boundary (``resume_settlements``, the one daemon
    startup, every intake boundary and ``merge-settle`` all cross) must
    reconstruct exactly one intent, project it once now that the Backlog
    mapping is available, and duplicate no verdict, stack membership,
    settlement, merge or wake."""

    transport = _wire_backlog_linear(acceptance)
    admitted, verdict = _stack_member_approval(acceptance)
    await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    effect_id = f"linear:ENG-20:review:{record.review_id}"

    # Rewind to the pre-fix persisted shape: approved review, recorded
    # settlement, stack member fenced -- and zero approval effects.
    with acceptance.database.transaction() as connection:
        connection.execute("DELETE FROM external_effects")
    assert _approval_effect_rows(acceptance, "ENG-20") == []
    before = {
        "reviews": _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM reviews WHERE issue_id = ?",
            ("ENG-20",),
        ),
        "recorded": _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM events WHERE event_type = "
            "'review.recorded' AND aggregate_id = ?",
            (record.review_id,),
        ),
        "settlements": _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM merge_settlements WHERE issue_id = ?",
            ("ENG-20",),
        ),
        "stack_members": _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM aggregate_stack_members "
            "WHERE issue_id = ?",
            ("ENG-20",),
        ),
    }
    transport.state_type = "backlog"
    reads_before = len(transport.operations)

    await acceptance.service.resume_settlements("demo")

    rows = _approval_effect_rows(acceptance, "ENG-20")
    assert len(rows) == 1
    assert rows[0]["effect_id"] == effect_id
    assert rows[0]["state"] == "completed"
    assert rows[0]["request"] == projection_request(
        "ENG-20", LinearProjection(status="Review", assignee_alias="operator")
    )
    assert _issue_updates(transport) == [
        {"id": "linear-eng-9", "input": {"stateId": "state-review"}}
    ]
    assert transport.operations[reads_before] == "Issue"
    # Nothing else was re-driven or duplicated.
    assert acceptance.github.merge_calls == []
    assert (
        _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM reviews WHERE issue_id = ?",
            ("ENG-20",),
        )
        == before["reviews"]
    )
    assert (
        _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM events WHERE event_type = "
            "'review.recorded' AND aggregate_id = ?",
            (record.review_id,),
        )
        == before["recorded"]
    )
    assert (
        _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM merge_settlements WHERE issue_id = ?",
            ("ENG-20",),
        )
        == before["settlements"]
    )
    assert (
        _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM aggregate_stack_members WHERE issue_id = ?",
            ("ENG-20",),
        )
        == before["stack_members"]
    )
    still = acceptance.service.current_review("ENG-20")
    assert still is not None
    assert (still.state, still.stack_state, still.merge_sha) == (
        "approved",
        "pending",
        None,
    )

    # Exactly once: a second ordinary resume boundary re-selects nothing.
    await acceptance.service.resume_settlements("demo")
    assert len(_issue_updates(transport)) == 1
    assert _approval_effect_rows(acceptance, "ENG-20")[0]["state"] == "completed"


@pytest.mark.asyncio
async def test_blocked_merge_never_discards_the_owed_review_projection(
    acceptance: Acceptance,
) -> None:
    """Packet 3, required test 1. The approval projection fails, the REAL
    merge path then blocks the review, and recovery must NOT complete the
    obligation: ``Review`` is still owed and was neither applied nor
    durably superseded, so the exact row stays pending for the boundary
    that can apply it.

    Before this correction the sweep completed EVERY matching row whenever
    ``record.state != 'approved'`` -- discarding a Review projection that
    had never been applied and that no later projection had replaced."""

    from hermes_orchestrator.github import MergeBlocked

    transport = _wire_backlog_linear(acceptance)
    acceptance.github.merge_error = MergeBlocked("base moved")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)

    assert outcome.state == "blocked"
    record = acceptance.service.current_review("ENG-9")
    assert record is not None and record.state == "blocked"
    effect_id = f"linear:ENG-9:review:{record.review_id}"
    assert _effect_row(acceptance, effect_id)["state"] == "pending"
    transport.state_type = "backlog"

    replayed = await acceptance.service.reconcile_returned_projections("demo")

    assert effect_id not in replayed
    row = _effect_row(acceptance, effect_id)
    assert row is not None
    assert row["state"] == "pending"
    assert row["response"] is None
    # Held, not written: no backward projection, and no claim left behind.
    assert _issue_updates(transport) == []
    assert (row["claim_owner"], row["claim_expires_at"]) == (None, None)
    assert acceptance.service.approval_projection_disposition(
        effect_id, "ENG-9"
    )[0] == "hold"


@pytest.mark.asyncio
async def test_reconciliation_required_holds_until_integration_reconcile(
    acceptance: Acceptance,
) -> None:
    """Packet 3, required test 2. ``reconciliation_required`` means the
    merge outcome is UNKNOWN. The pending approval projection must
    neither project backward nor disappear before the supported
    integration reconciliation resolves it; once that resolution marks
    the review merged and journals its own after-merge target, the
    obligation retires from that durable proof."""

    transport = _wire_backlog_linear(acceptance)
    admitted, verdict = _stack_member_approval(acceptance)
    await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    effect_id = f"linear:ENG-20:review:{record.review_id}"
    transport.state_type = "backlog"

    _set_review_state(acceptance, record.review_id, "reconciliation_required")

    assert await acceptance.service.reconcile_returned_projections("demo") == ()
    assert _effect_row(acceptance, effect_id)["state"] == "pending"
    assert _issue_updates(transport) == []
    action, reason = acceptance.service.approval_projection_disposition(
        effect_id, "ENG-20"
    )
    assert action == "hold"
    assert "integration reconciliation" in reason

    # The supported follow-on resolves the unknown merge and journals the
    # merge's own later target. Only THEN does the obligation retire.
    _set_review_state(
        acceptance, record.review_id, "merged", merge_sha=merge_sha_for(THIRD)
    )
    _journal_effect(
        acceptance,
        f"linear:ENG-20:after-merge:{record.review_id}",
        "ENG-20",
        "Done",
    )

    replayed = await acceptance.service.reconcile_returned_projections("demo")

    assert effect_id in replayed
    row = _effect_row(acceptance, effect_id)
    assert row["state"] == "completed"
    assert row["response"]["retired"] is True
    assert f"linear:ENG-20:after-merge:{record.review_id}" in row["response"]["reason"]
    assert _issue_updates(transport) == []


@pytest.mark.asyncio
async def test_merged_review_still_projects_until_its_done_target_is_durable(
    acceptance: Acceptance,
) -> None:
    """Packet 3. ``state != 'approved'`` is NOT proof that another
    projection happened. A merged review whose own after-merge Done/QA
    intent is not yet durable still owes its ``Review`` move -- the issue
    really is in review until the merge projects its own target -- so the
    sweep retries it instead of silently retiring the obligation."""

    transport = _wire_backlog_linear(acceptance)
    admitted, verdict = _stack_member_approval(acceptance)
    await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    effect_id = f"linear:ENG-20:review:{record.review_id}"
    transport.state_type = "backlog"
    _set_review_state(
        acceptance, record.review_id, "merged", merge_sha=merge_sha_for(THIRD)
    )

    replayed = await acceptance.service.reconcile_returned_projections("demo")

    assert effect_id in replayed
    assert _issue_updates(transport) == [
        {"id": "linear-eng-9", "input": {"stateId": "state-review"}}
    ]
    assert _effect_row(acceptance, effect_id)["state"] == "completed"


@pytest.mark.asyncio
async def test_every_reachable_review_state_disposes_its_approval_projection(
    acceptance: Acceptance,
) -> None:
    """Packet 3, required test 3. For ``stale``, ``qa_rejected``,
    ``externally_integrated``, ``merged``, ``superseded`` and the
    corrections/rework outcome, resolve the EXACT review the effect names
    -- independent of ``current_review``'s live set, which excludes four
    of them outright -- and assert the specified replay/retire result,
    zero backward writes, and no permanently pending residue.

    Each retire is driven from a DURABLE later-target proof journaled by
    the path that owns it, never from ``state != 'approved'``."""

    transport = _wire_backlog_linear(acceptance)
    admitted, verdict = _stack_member_approval(acceptance)
    await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    review_id = record.review_id
    effect_id = f"linear:ENG-20:review:{review_id}"
    transport.state_type = "backlog"

    def reset_pending() -> None:
        with acceptance.database.transaction() as connection:
            connection.execute(
                "DELETE FROM external_effects WHERE effect_id != ?", (effect_id,)
            )
            connection.execute(
                "UPDATE external_effects SET state = 'pending', "
                "response_json = NULL, claim_owner = NULL, "
                "claim_expires_at = NULL WHERE effect_id = ?",
                (effect_id,),
            )

    # 1. No durable proof of the later target yet: every non-terminal
    #    outcome HOLDS -- the obligation is never discarded.
    for state in ("qa_rejected", "corrections_required", "stale", "superseded"):
        reset_pending()
        _set_review_state(acceptance, review_id, state)
        assert await acceptance.service.reconcile_returned_projections("demo") == ()
        assert _effect_row(acceptance, effect_id)["state"] == "pending"
        assert _issue_updates(transport) == []
        assert acceptance.service.approval_projection_disposition(
            effect_id, "ENG-20"
        )[0] == "hold"

    # 2. With the exact durable proof of the later target, each retires --
    #    completed WITHOUT a write, carrying the proof as its reason.
    proofs = {
        "qa_rejected": (f"linear:ENG-20:qa-rejected:{review_id}", "In Development"),
        "corrections_required": (
            f"linear:ENG-20:corrections:{review_id}",
            "In Development",
        ),
        "merged": (f"linear:ENG-20:after-merge:{review_id}", "Done"),
        "externally_integrated": (
            f"linear:ENG-20:after-merge:{review_id}",
            "Done",
        ),
    }
    for state, (proof_id, status) in proofs.items():
        reset_pending()
        _set_review_state(acceptance, review_id, state)
        _journal_effect(acceptance, proof_id, "ENG-20", status)
        replayed = await acceptance.service.reconcile_returned_projections("demo")
        assert effect_id in replayed, state
        row = _effect_row(acceptance, effect_id)
        assert row["state"] == "completed", state
        assert row["response"]["retired"] is True, state
        assert proof_id in row["response"]["reason"], state
        # Zero BACKWARD writes: the retired approval never moved the issue
        # to Review. (A ``qa-rejected``/``corrections`` return intent is
        # itself owned by this same sweep and legitimately applies its own
        # forward-to-In-Development move.)
        assert _review_updates(transport) == [], state
        assert (row["claim_owner"], row["claim_expires_at"]) == (None, None)

    # 3. ``stale``/``superseded`` retire from the NEWER review's own
    #    durable intent -- and correction 4f392a0c packet 2: that means a
    #    REAL later ``reviews`` row for this exact project and issue, not
    #    a review-looking effect id with no review behind it. (This test
    #    previously journaled only the effect, which codified exactly the
    #    unbound proof the correction rejects.)
    newer_id = "review:demo:evt-newer"
    _seed_later_review(acceptance, review_id=newer_id)
    for state in ("stale", "superseded"):
        reset_pending()
        _set_review_state(acceptance, review_id, state)
        # The replacing review has already applied its own Review move,
        # so the sweep re-drives nothing and any write here would be the
        # retired obligation's.
        _journal_effect(
            acceptance,
            f"linear:ENG-20:review:{newer_id}",
            "ENG-20",
            "Review",
            completed=True,
        )
        replayed = await acceptance.service.reconcile_returned_projections("demo")
        assert effect_id in replayed, state
        row = _effect_row(acceptance, effect_id)
        assert row["state"] == "completed", state
        assert f"linear:ENG-20:review:{newer_id}" in row["response"]["reason"], state
        assert _review_updates(transport) == [], state


# -- INFRA-349 packet 2: the durable per-issue execution claim ----------


class _BarrierTransport:
    """The shared fake Linear transport, with a one-shot barrier.

    Wraps the harness's own ``RecordingLinearTransport`` so BOTH racing
    workers -- each over its own sqlite connection -- read and write the
    same Linear state, and so a caller can park the winner inside its
    first live read while the other worker runs to completion. That is
    the exact window the reproduction in packet 2 exploited."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.reading = asyncio.Event()
        self.release = asyncio.Event()
        self.armed = True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def state_type(self) -> str | None:
        return self._inner.state_type

    @state_type.setter
    def state_type(self, value: str | None) -> None:
        self._inner.state_type = value

    async def execute(
        self, operation: str, query: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        if operation == "Issue" and self.armed:
            self.armed = False
            self.reading.set()
            await self.release.wait()
        return await self._inner.execute(operation, query, variables)


def _second_connection_service(acceptance: Acceptance, transport: Any) -> Any:
    """A second, independent ``ReviewService`` over its OWN ``Database``
    connection to the SAME sqlite file, with its own real
    ``LinearClient`` sharing the one fake transport -- process-shaped,
    exactly as a second daemon or CLI reconciling the same pending
    projection would be."""

    from hermes_orchestrator.acceptance import AcceptanceGates
    from hermes_orchestrator.db import Database as _Database
    from hermes_orchestrator.events import EventStore as _EventStore
    from hermes_orchestrator.merge import IntegrationMerge
    from hermes_orchestrator.qa import QaRouter
    from hermes_orchestrator.queue import QueueService
    from hermes_orchestrator.reviews import ReviewService
    from hermes_orchestrator.settlement import MergeSettlements
    from tests.integration.test_codex_merge_acceptance import PROJECTS

    database = _Database.open(acceptance.root / "state.db")
    events = _EventStore(database)
    queue = QueueService(database, events, {"demo"}, now=lambda: NOW)
    service = ReviewService(
        database=database,
        events=events,
        projects=PROJECTS,
        queue=queue,
        github=acceptance.guarded_github,
        merge=IntegrationMerge(
            projects=PROJECTS, github=acceptance.guarded_github, git=acceptance.git
        ),
        window=acceptance.window,
        linear=_linear_client(database, transport),
        qa=QaRouter(database=database, events=events),
        lead=acceptance.claude,
        settlements=MergeSettlements(database, events, now=lambda: NOW),
        acceptance=AcceptanceGates(database, events=events, now=lambda: NOW),
        now=lambda: NOW,
    )
    return service, database


def _linear_client(database: Any, transport: Any) -> Any:
    from hermes_orchestrator.linear import ExternalEffectStore, LinearClient

    return LinearClient(
        transport=transport,
        effects=ExternalEffectStore(database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )


async def _pending_approval(acceptance: Acceptance) -> tuple[Any, str, Any, Any]:
    """An approved, aggregate-fenced stack member whose Linear projection
    is durably pending because the Backlog mapping was not yet
    resolvable, with the shared barrier transport wired in."""

    transport = _BarrierTransport(_wire_backlog_linear(acceptance))
    acceptance.service._linear = _linear_client(acceptance.database, transport)
    transport.armed = False
    admitted, verdict = _stack_member_approval(acceptance)
    await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    effect_id = f"linear:ENG-20:review:{record.review_id}"
    assert _effect_row(acceptance, effect_id)["state"] == "pending"
    transport.state_type = "backlog"
    transport.armed = True
    return record, effect_id, transport, admitted


@pytest.mark.asyncio
async def test_racing_recovery_and_fresh_approval_cross_the_boundary_once(
    acceptance: Acceptance,
) -> None:
    """Packet 2, required test 1. Two connections, two workers, one
    pending approval effect: the recovery sweep and the fresh approval
    path race for the same obligation.

    The reproduction in packet 2 recorded ``initial_reads=2`` and
    ``issue_update_calls=2`` -- the effect row's primary key made the
    INTENT unique and left the EXECUTION unserialized. With the durable
    per-issue execution claim, the loser never even reads Linear: this
    asserts exactly ONE initial read, exactly ONE ``IssueUpdate`` and one
    completed effect, which is strictly stronger than "one write"."""

    _, effect_id, transport, admitted = await _pending_approval(acceptance)
    other, other_db = _second_connection_service(acceptance, transport)
    try:
        verdict = _stack_member_approval(acceptance)[1]
        reads_before = transport.operations.count("Issue")

        async def recovery() -> Any:
            return await acceptance.service.reconcile_returned_projections("demo")

        async def fresh() -> Any:
            # Wait until the winner is parked INSIDE its first live read,
            # then run the whole competing path against the same row.
            await transport.reading.wait()
            try:
                return await other.complete_review(admitted, "ENG-20", verdict)
            finally:
                transport.release.set()

        replayed, _ = await asyncio.gather(recovery(), fresh())

        assert replayed == (effect_id,)
        assert _issue_updates(transport) == [
            {"id": "linear-eng-9", "input": {"stateId": "state-review"}}
        ]
        # One initial read (INFRA-487: the update's own answer verifies
        # it, so there is no re-read) -- the LOSER never reached Linear
        # at all. Packet 2's reproduction recorded two initial reads and
        # two updates here.
        assert transport.operations.count("Issue") - reads_before == 1
        row = _effect_row(acceptance, effect_id)
        assert row["state"] == "completed"
        assert (row["claim_owner"], row["claim_expires_at"]) == (None, None)
        assert _count(
            acceptance,
            "SELECT COUNT(*) AS n FROM reviews WHERE issue_id = ?",
            ("ENG-20",),
        ) == 1
        assert acceptance.github.merge_calls == []
    finally:
        other_db.close()


@pytest.mark.asyncio
async def test_review_projection_is_never_written_after_a_later_done(
    acceptance: Acceptance,
) -> None:
    """Packet 2, required test 2. The settled-merge ``Done`` projection is
    the LATER lifecycle target for the issue. The approval worker reads
    FIRST and resumes LAST -- exactly the interleaving packet 2's
    reproduction used to write ``Review`` over a ``Done`` that had already
    landed.

    Both workers run through production entry points over their own
    connections: the approval through ``reconcile_returned_projections``
    and the later target through ``reconcile_post_merge_projections``.
    The per-issue execution claim the approval holds refuses the Done
    worker outright while it is parked in its read, so ``Done`` lands
    strictly AFTER the ``Review`` it is ordered against -- never before --
    and the final Linear state is ``Done``."""

    from hermes_orchestrator.linear import ExternalEffectStore

    record, effect_id, transport, _ = await _pending_approval(acceptance)
    other, other_db = _second_connection_service(acceptance, transport)
    try:
        _set_review_state(
            acceptance,
            record.review_id,
            "merged",
            merge_sha=merge_sha_for(THIRD),
            projection_json=LinearProjection(
                status="Done", assignee_alias="operator"
            ).model_dump_json(),
        )
        done_effect = f"linear:ENG-20:after-merge:{record.review_id}"

        async def approval() -> Any:
            return await acceptance.service.reconcile_returned_projections("demo")

        async def later_done() -> Any:
            await transport.reading.wait()
            # The merged review's own Done intent -- journaled exactly as
            # ``_project_after_merge`` journals it -- arrives while the
            # approval worker is parked inside its first live read.
            ExternalEffectStore(other_db).begin(
                done_effect,
                target="ENG-20",
                request=projection_request(
                    "ENG-20",
                    LinearProjection(status="Done", assignee_alias="operator"),
                ),
            )
            replayed = await other.reconcile_post_merge_projections("demo")
            transport.release.set()
            return replayed

        replayed, done_replayed = await asyncio.gather(approval(), later_done())

        # The Done worker was refused while the approval held the issue:
        # exactly one write happened, and it was the Review the approval
        # had already been authorized for.
        assert done_replayed == ()
        assert replayed == (effect_id,)
        assert _issue_updates(transport) == [
            {"id": "linear-eng-9", "input": {"stateId": "state-review"}}
        ]
        assert _effect_row(acceptance, done_effect)["state"] == "pending"

        # ... and the later target then lands, unblocked, through the same
        # production sweep, with no claim left behind by the refusal.
        assert await other.reconcile_post_merge_projections("demo") == (done_effect,)
        assert transport.state_id == "state-done"
        assert _effect_row(acceptance, done_effect)["state"] == "completed"
        assert _effect_row(acceptance, done_effect)["claim_owner"] is None
        # Review was written BEFORE Done and never after it.
        assert [
            update["input"]["stateId"] for update in _issue_updates(transport)
        ] == ["state-review", "state-done"]
    finally:
        other_db.close()


@pytest.mark.asyncio
async def test_a_stale_approval_retires_against_a_landed_later_target(
    acceptance: Acceptance,
) -> None:
    """Packet 2, required test 2 (the reverse interleaving) and required
    test 3's QA variant. The later lifecycle projection lands FIRST; the
    approval worker then resumes and must retire its obligation from that
    durable proof rather than writing ``Review`` from its pre-race read.

    Proven for both later targets an issue can reach, each through the
    production entry point that owns it: ``Done`` through
    ``LinearQueueReconciler.project_completed`` (the only owner of the
    ``merge-settled-done`` prefix) and ``QA`` through
    ``reconcile_post_merge_projections``."""

    for issue_status, expected_state_id in (("Done", "state-done"), ("QA", "state-qa")):
        room = acceptance.root / issue_status
        room.mkdir()
        harness = Acceptance(room)
        try:
            record, effect_id, transport, _ = await _pending_approval(harness)
            transport.armed = False
            _set_review_state(
                harness,
                record.review_id,
                "merged",
                merge_sha=merge_sha_for(THIRD),
                projection_json=LinearProjection(
                    status=issue_status, assignee_alias="operator"
                ).model_dump_json(),
            )
            later = await _land_later_target(
                harness, record, transport, issue_status
            )
            assert transport.state_id == expected_state_id
            writes = len(_issue_updates(transport))

            replayed = await harness.service.reconcile_returned_projections("demo")

            assert replayed == (effect_id,)
            row = _effect_row(harness, effect_id)
            assert row["state"] == "completed"
            assert row["response"]["retired"] is True
            assert later in row["response"]["reason"]
            # Zero further writes, and Linear stayed at the later target.
            assert len(_issue_updates(transport)) == writes
            assert transport.state_id == expected_state_id
            assert _review_updates(transport) == []
        finally:
            harness.close()


async def _land_later_target(
    harness: Acceptance, record: Any, transport: Any, issue_status: str
) -> str:
    """Land the issue's later lifecycle target through the production
    entry point that owns it, and return its effect id."""

    from hermes_orchestrator.events import EventStore as _EventStore
    from hermes_orchestrator.linear_reconcile import LinearQueueReconciler
    from hermes_orchestrator.queue import QueueService

    if issue_status == "QA":
        # The merged review's own after-merge target, replayed by the
        # post-merge sweep. ``Backlog -> QA`` is an ordinary forward move.
        from hermes_orchestrator.linear import ExternalEffectStore

        effect_id = f"linear:ENG-20:after-merge:{record.review_id}"
        ExternalEffectStore(harness.database).begin(
            effect_id,
            target="ENG-20",
            request=projection_request(
                "ENG-20", LinearProjection(status="QA", assignee_alias="operator")
            ),
        )
        assert await harness.service.reconcile_post_merge_projections("demo") == (
            effect_id,
        )
        return effect_id

    # ``Done`` from a planning source is reachable ONLY through the
    # evidence-bound settled-merge carve-out, whose sole production owner
    # is ``LinearQueueReconciler.project_completed``.
    effect_id = f"linear:ENG-20:merge-settled-done:{record.review_id}"
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-20'"
        )
        connection.execute(
            "UPDATE merge_settlements SET state = 'settled' WHERE settlement_id = ?",
            (record.review_id,),
        )

    class _Reads:
        def get_issue(self, issue_id: str) -> Any:
            from hermes_orchestrator.linear import LinearIssue

            return LinearIssue(
                issue_id=issue_id,
                linear_id="linear-eng-9",
                status="Backlog",
                state_id=BACKLOG_STATE_ID,
                assignee_id="user-operator",
                team_id="team-engineering",
                revision="backlog-r1",
                state_type="backlog",
            )

    events = _EventStore(harness.database)
    reconciler = LinearQueueReconciler(
        harness.database,
        queue=QueueService(
            harness.database, events, registered_projects=(), now=lambda: NOW
        ),
        linear_reads=_Reads(),
        events=events,
        linear_writer=harness.service._linear,
    )
    report = await reconciler.project_completed("demo")
    assert report.completed == 1, report
    return effect_id


@pytest.mark.asyncio
async def test_an_interrupted_claimed_execution_replays_without_duplication(
    acceptance: Acceptance,
) -> None:
    """Packet 2, required test 3. A worker that died mid-execution leaves
    a LAPSED claim, never a permanent one. The same supported recovery
    operation (``resume_settlements``) re-claims and converges.

    Two interruption shapes are covered: one where the mutation never
    landed (recovery applies it exactly once) and one where the mutation
    HAD already landed before the interruption (recovery converges on the
    recorded result with no duplicate ``IssueUpdate``)."""

    _, effect_id, transport, _ = await _pending_approval(acceptance)
    transport.armed = False

    # An interrupted claimed execution: the claim is durable, and lapsed.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET claim_owner = 'dead-worker', "
            "claim_expires_at = '2000-01-01T00:00:00+00:00' "
            "WHERE effect_id = ?",
            (effect_id,),
        )
    assert _effect_row(acceptance, effect_id)["claim_owner"] == "dead-worker"

    await acceptance.service.resume_settlements("demo")

    assert _issue_updates(transport) == [
        {"id": "linear-eng-9", "input": {"stateId": "state-review"}}
    ]
    row = _effect_row(acceptance, effect_id)
    assert row["state"] == "completed"
    assert (row["claim_owner"], row["claim_expires_at"]) == (None, None)

    # The other interruption shape: the mutation landed, the completion
    # did not. Recovery re-claims and converges on the SAME result with
    # no second mutation.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET state = 'pending', "
            "response_json = NULL, claim_owner = 'dead-worker', "
            "claim_expires_at = '2000-01-01T00:00:00+00:00' "
            "WHERE effect_id = ?",
            (effect_id,),
        )

    await acceptance.service.resume_settlements("demo")

    assert len(_issue_updates(transport)) == 1
    row = _effect_row(acceptance, effect_id)
    assert row["state"] == "completed"
    assert (row["claim_owner"], row["claim_expires_at"]) == (None, None)


# -- INFRA-349, Sol correction 4f392a0c -------------------------------
#
# Packet 1: EVERY Linear lifecycle projection that can supersede an
#   approval's Review move goes through the same per-issue claim -- the
#   acceptance-satisfied Done that reproduced the rollback included.
# Packet 2: supersession proof is resolved from durable REVIEW identity.


class _MultiIssueTransport:
    """A fake Linear transport that models ONE STATE PER ISSUE, carries a
    one-shot barrier, and records -- for every mutation -- which effect
    rows held a live per-issue execution claim at that instant.

    A projection that crossed the boundary through a direct
    ``LinearClient.project`` call instead of the claim shows up here as a
    mutation whose recorded claim set is EMPTY."""

    def __init__(self, database: Any) -> None:
        self._database = database
        self.operations: list[str] = []
        self.variables: list[dict[str, Any]] = []
        self.states: dict[str, dict[str, Any]] = {}
        self.claims_at_mutation: list[tuple[str | None, list[str]]] = []
        self.reading = asyncio.Event()
        self.release = asyncio.Event()
        self.armed = False

    def issue(
        self,
        issue_id: str,
        *,
        state_id: str = "state-development",
        state_type: str | None = "started",
        assignee_id: str | None = "user-operator",
    ) -> None:
        self.states[issue_id] = {
            "state_id": state_id,
            "state_type": state_type,
            "assignee_id": assignee_id,
            "revision": f"{issue_id}-r1",
        }

    def state_id_of(self, issue_id: str) -> str:
        return str(self.states[issue_id]["state_id"])

    def _live_claims(self) -> list[str]:
        return [
            str(row["effect_id"])
            for row in self._database.execute(
                "SELECT effect_id FROM external_effects "
                "WHERE adapter = 'linear' AND operation = 'project' "
                "AND claim_owner IS NOT NULL AND claim_expires_at > ?",
                (NOW.isoformat(),),
            ).fetchall()
        ]

    async def execute(
        self, operation: str, query: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        self.operations.append(operation)
        self.variables.append(variables)
        issue_id = str(variables["id"])
        if operation == "Issue":
            if self.armed:
                self.armed = False
                self.reading.set()
                await self.release.wait()
            self.states.setdefault(issue_id, {})
            entry = self.states[issue_id]
            entry.setdefault("state_id", "state-development")
            entry.setdefault("state_type", "started")
            entry.setdefault("assignee_id", "user-operator")
            entry.setdefault("revision", f"{issue_id}-r1")
            state: dict[str, Any] = {"id": entry["state_id"], "name": issue_id}
            if entry["state_type"] is not None:
                state["type"] = entry["state_type"]
            return {
                "issue": {
                    "id": f"linear-{issue_id.lower()}",
                    "identifier": issue_id,
                    "updatedAt": entry["revision"],
                    "state": state,
                    "assignee": (
                        {"id": entry["assignee_id"]}
                        if entry["assignee_id"] is not None
                        else None
                    ),
                    "team": {"id": "team-engineering"},
                }
            }
        # A mutation: record whether ANY live claim was held for it.
        self.claims_at_mutation.append(
            (variables["input"].get("stateId"), self._live_claims())
        )
        target_issue = None
        for candidate in self.states:
            if f"linear-{candidate.lower()}" == issue_id:
                target_issue = candidate
                break
        entry = self.states[target_issue or issue_id]
        update = variables["input"]
        if "stateId" in update:
            entry["state_id"] = update["stateId"]
            entry["state_type"] = None
        if "assigneeId" in update:
            entry["assignee_id"] = update["assigneeId"]
        entry["revision"] = f"{entry['revision']}+"
        return {
            "issueUpdate": {
                "success": True,
                "issue": {
                    "id": issue_id,
                    "updatedAt": entry["revision"],
                    "state": {"id": entry["state_id"]},
                    "assignee": (
                        {"id": entry["assignee_id"]}
                        if entry["assignee_id"] is not None
                        else None
                    ),
                },
            }
        }


def _claimed_transport(acceptance: Acceptance, *issue_ids: str) -> Any:
    """Compose the REAL ``LinearClient`` over :class:`_MultiIssueTransport`,
    with every named issue starting at the configured ``In Development``
    state a candidate under review really sits in."""

    transport = _MultiIssueTransport(acceptance.database)
    for issue_id in issue_ids or ("ENG-9",):
        transport.issue(issue_id)
    acceptance.service._linear = _linear_client(acceptance.database, transport)
    return transport


def _repairs(result: Any) -> list[str]:
    return [repair.action for repair in result]


async def _merged_with_a_satisfied_gate(acceptance: Acceptance) -> tuple[Any, str]:
    """ENG-9 merged under a REQUIRED acceptance gate that the operator has
    since satisfied: the issue sits in ``post_merge_acceptance`` and
    Linear at ``In Development`` (the gate's own hold projection), with an
    exact settled-merge proof behind it."""

    acceptance.gates.require(
        "ENG-9", instruction_id="chat-9", predicates=("operator_signoff",)
    )
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged", outcome
    assert acceptance.queue.get("ENG-9").state is IssueState.POST_MERGE_ACCEPTANCE
    acceptance.gates.satisfy("ENG-9", evidence={"operator_signoff": "yes"})
    return outcome, outcome.review_id


def _reopen_approval_obligation(acceptance: Acceptance, review_id: str) -> str:
    """The exact shape packet 1 reproduces: this issue's approval
    projection is owed again -- a worker is replaying the durable
    ``linear:<issue>:review:<review>`` intent -- while the issue itself
    has already merged and its acceptance gate is satisfied.

    The review's own after-merge Done/QA intent does not exist (the gate
    HELD it to ``In Development`` instead), so the ordering guard
    correctly says the Review move is still owed and the worker really
    does read Linear -- which is what makes the race reachable at all."""

    effect_id = approval_projection_effect_id("ENG-9", review_id)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET state = 'pending', "
            "response_json = NULL, claim_owner = NULL, "
            "claim_expires_at = NULL WHERE effect_id = ?",
            (effect_id,),
        )
    return effect_id


@pytest.mark.asyncio
async def test_acceptance_satisfied_done_cannot_bypass_a_live_approval_claim(
    acceptance: Acceptance,
) -> None:
    """Packet 1, required test 1. Two connections, a barrier after the
    pending approval has read ``In Development``, and
    ``reconcile_acceptance`` driving an EXACT satisfied merged gate to
    Done on the other one.

    The reproduction in packet 1 recorded ``IssueUpdate`` order
    ``['state-done', 'state-review']`` and a final Linear state of
    ``Review``: the acceptance-satisfied Done called
    ``LinearClient.project`` directly and ignored the live per-issue
    claim, so the obsolete approval resumed and wrote over it. The Done
    path now journals its intent before its first live read and takes the
    SAME claim, so it cannot cross the boundary at all while the approval
    holds the issue -- and Review is never written after Done."""

    transport = _claimed_transport(acceptance)
    _, review_id = await _merged_with_a_satisfied_gate(acceptance)
    approval_effect = _reopen_approval_obligation(acceptance, review_id)
    other, other_db = _second_connection_service(acceptance, transport)
    try:
        assert transport.state_id_of("ENG-9") == "state-development"
        transport.armed = True
        writes_before = len(_issue_updates(transport))

        async def approval() -> Any:
            return await acceptance.service.reconcile_returned_projections("demo")

        async def satisfied_done() -> Any:
            await transport.reading.wait()
            repairs = await other.reconcile_acceptance("demo")
            transport.release.set()
            return repairs

        replayed, repairs = await asyncio.wait_for(
            asyncio.gather(approval(), satisfied_done()), timeout=30
        )

        # The Done worker was refused the live claim: it journaled its
        # intent, wrote nothing, and reported the hold.
        assert _repairs(repairs) == ["held"]
        satisfied_effect = "linear:ENG-9:acceptance-satisfied:chat-9"
        assert _effect_row(acceptance, satisfied_effect)["state"] == "pending"
        assert approval_effect in replayed
        # Exactly one write happened in the window, and it was the
        # approval's Review -- no Done was written under it.
        assert [
            update["input"]["stateId"]
            for update in _issue_updates(transport)[writes_before:]
        ] == ["state-review"]
        assert transport.state_id_of("ENG-9") == "state-review"
    finally:
        other_db.close()


@pytest.mark.asyncio
async def test_the_losing_done_intent_replays_to_done_at_the_recovery_boundary(
    acceptance: Acceptance,
) -> None:
    """Packet 1, required test 2. The intent the losing Done worker left
    pending is replayed at the supported recovery boundary -- it now
    rides ``reconcile_returned_projections``, the same
    ``resume_settlements`` pass the acceptance sweep itself crosses -- and
    converges: the final Linear state is Done, each effective mutation
    happened exactly once, and no claim is left behind."""

    transport = _claimed_transport(acceptance)
    _, review_id = await _merged_with_a_satisfied_gate(acceptance)
    approval_effect = _reopen_approval_obligation(acceptance, review_id)
    other, other_db = _second_connection_service(acceptance, transport)
    try:
        transport.armed = True
        writes_before = len(_issue_updates(transport))

        async def approval() -> Any:
            return await acceptance.service.reconcile_returned_projections("demo")

        async def satisfied_done() -> Any:
            await transport.reading.wait()
            repairs = await other.reconcile_acceptance("demo")
            transport.release.set()
            return repairs

        await asyncio.wait_for(
            asyncio.gather(approval(), satisfied_done()), timeout=30
        )
        satisfied_effect = "linear:ENG-9:acceptance-satisfied:chat-9"
        assert _effect_row(acceptance, satisfied_effect)["state"] == "pending"
        writes = len(_issue_updates(transport))

        replayed = await acceptance.service.reconcile_returned_projections("demo")

        assert satisfied_effect in replayed
        assert transport.state_id_of("ENG-9") == "state-done"
        assert [
            update["input"]["stateId"]
            for update in _issue_updates(transport)[writes:]
        ] == ["state-done"]
        # Each effective mutation in the race window happened exactly
        # once -- the approval's Review, then the replayed Done -- and no
        # claim remains on any of this issue's journal rows.
        statuses = [
            update["input"]["stateId"]
            for update in _issue_updates(transport)[writes_before:]
        ]
        assert statuses == ["state-review", "state-done"]
        assert statuses[-1] == "state-done"
        assert _effect_row(acceptance, satisfied_effect)["state"] == "completed"
        assert _effect_row(acceptance, approval_effect)["claim_owner"] is None
        assert acceptance.database.execute(
            "SELECT COUNT(*) AS n FROM external_effects "
            "WHERE claim_owner IS NOT NULL"
        ).fetchone()["n"] == 0

        # Stable: a further boundary re-selects nothing and writes nothing.
        assert await acceptance.service.reconcile_returned_projections("demo") == ()
        assert (
            len(_issue_updates(transport)) - writes_before == len(statuses)
        )
    finally:
        other_db.close()


def _direct_projection_callers() -> set[str]:
    """Every ``ReviewService`` method that calls ``self._linear.project``."""

    import ast

    source = Path(hermes_orchestrator.reviews.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    callers: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and inner.func.attr == "project"
                and isinstance(inner.func.value, ast.Attribute)
                and inner.func.value.attr == "_linear"
            ):
                callers.add(node.name)
    return callers


@pytest.mark.asyncio
async def test_every_lifecycle_projection_entry_point_holds_the_claim(
    acceptance: Acceptance,
) -> None:
    """Packet 1, required test 3. Every reachable superseding QA/Done (and
    return) projection that shares an issue's journal crosses the
    mutation boundary UNDER the per-issue claim rather than through a
    direct ``LinearClient.project`` call.

    The transport records, for each ``IssueUpdate``, which effect rows
    held a live claim at that instant. A direct call -- the defect packet
    1 names at ``reviews.py`` 3918/4475/7475 and in the acceptance pair
    -- shows up here as a mutation with an EMPTY claim set."""

    transport = _claimed_transport(acceptance, "ENG-9", "ENG-10")
    # 1. approval -> Review, 2. acceptance hold -> In Development
    #    (both through the ordinary settlement), on a gated issue.
    await _merged_with_a_satisfied_gate(acceptance)
    # 3. acceptance-satisfied -> Done.
    assert _repairs(await acceptance.service.reconcile_acceptance("demo")) == [
        "completed"
    ]
    # 4. an ordinary (ungated) merge's after-merge target -> QA.
    second = await acceptance.submit(
        "ENG-10", sha=FOURTH, pr_number=15, qa_origin="ryan_assigned"
    )
    assert second.state == "merged", second
    # 5. a QA rejection's return-to-lead -> In Development.
    await acceptance.service.reject_from_qa(
        "ENG-10", reason="qa found a defect", evidence="trace"
    )

    assert len(transport.claims_at_mutation) >= 4
    unclaimed = [
        state_id
        for state_id, claims in transport.claims_at_mutation
        if not claims
    ]
    assert unclaimed == [], transport.claims_at_mutation
    # Every mutation is attributable to a live claim, and none survives.
    assert acceptance.database.execute(
        "SELECT COUNT(*) AS n FROM external_effects WHERE claim_owner IS NOT NULL"
    ).fetchone()["n"] == 0
    # ... and structurally, no direct-call escape hatch is left in the
    # module at all: EVERY ``self._linear.project`` call site lives either
    # in the claim owner itself or in the legal-walk applier it drives
    # under a held claim. A new projection path that called the client
    # directly -- the defect packet 1 names -- would fail here even if no
    # test happened to exercise it.
    assert _direct_projection_callers() == {
        "_execute_projection_under_claim",
        "_apply_after_merge_target",
    }


# -- INFRA-349, Sol correction 4f392a0c packet 2 ------------------------
#
# Supersession proof is DURABLE REVIEW IDENTITY. The previous rule
# returned the first later effect for the issue whose id merely did not
# end with the old review id, so an unrelated
# ``linear:ENG-20:activation:unrelated`` row -- naming no review at all
# -- retired a live obligation and was reported as "a newer review's
# intent".


async def _stale_approval(
    acceptance: Acceptance, state: str = "stale"
) -> tuple[str, str]:
    """A pending approval obligation whose own review is ``stale`` (or
    ``superseded``): held unless a genuine replacement is proven."""

    transport = _wire_backlog_linear(acceptance)
    transport.state_type = "backlog"
    admitted, verdict = _stack_member_approval(acceptance)
    await acceptance.service.complete_review(admitted, "ENG-20", verdict)
    record = acceptance.service.current_review("ENG-20")
    assert record is not None
    _set_review_state(acceptance, record.review_id, state)
    effect_id = approval_projection_effect_id("ENG-20", record.review_id)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET state = 'pending', "
            "response_json = NULL, claim_owner = NULL, "
            "claim_expires_at = NULL WHERE effect_id = ?",
            (effect_id,),
        )
    return effect_id, record.review_id


@pytest.mark.asyncio
async def test_a_real_later_review_and_its_exact_intent_prove_supersession(
    acceptance: Acceptance,
) -> None:
    """Packet 2, required test 1. For ``stale`` and ``superseded``, a REAL
    later ``reviews`` row for the same project and issue, carrying its own
    deterministic approval intent, is the proof -- and the retirement
    records that exact effect id, with zero backward writes."""

    for state in ("stale", "superseded"):
        room = acceptance.root / f"proof-{state}"
        room.mkdir()
        harness = Acceptance(room)
        try:
            effect_id, _ = await _stale_approval(harness, state)
            transport = harness.service._linear._transport
            writes = len(_issue_updates(transport))

            # Without the replacement, the obligation is HELD.
            assert await harness.service.reconcile_returned_projections("demo") == ()
            assert _effect_row(harness, effect_id)["state"] == "pending"

            newer = _seed_later_review(
                harness, review_id=f"review:demo:evt-{state}-newer"
            )
            proof = approval_projection_effect_id("ENG-20", newer)
            _journal_effect(harness, proof, "ENG-20", "Review", completed=True)

            replayed = await harness.service.reconcile_returned_projections("demo")

            assert replayed == (effect_id,), state
            row = _effect_row(harness, effect_id)
            assert row["state"] == "completed", state
            assert row["response"]["retired"] is True, state
            assert proof in row["response"]["reason"], state
            # Zero writes of ANY kind since the obligation was reopened:
            # the retirement never touched Linear.
            assert _issue_updates(transport)[writes:] == [], state
        finally:
            harness.close()


@pytest.mark.asyncio
async def test_an_unrelated_later_projection_is_not_supersession_proof(
    acceptance: Acceptance,
) -> None:
    """Packet 2, required test 2. The exact production-store reproduction:
    a later ``activation`` projection for the same issue -- and equally an
    acceptance or return projection -- names NO review, so it is not
    proof. The old approval stays pending and held."""

    effect_id, _ = await _stale_approval(acceptance)
    transport = acceptance.service._linear._transport
    writes = len(_issue_updates(transport))

    for unrelated, status in (
        ("linear:ENG-20:activation:unrelated", "In Development"),
        ("linear:ENG-20:acceptance-hold:review:demo:other", "In Development"),
        ("linear:ENG-20:corrections:review:demo:other", "In Development"),
        ("linear:ENG-20:qa-rejected:review:demo:other", "In Development"),
    ):
        _journal_effect(acceptance, unrelated, "ENG-20", status, completed=True)
        assert await acceptance.service.reconcile_returned_projections("demo") == (), (
            unrelated
        )
        row = _effect_row(acceptance, effect_id)
        assert row["state"] == "pending", unrelated
        assert row["response"] is None, unrelated
        action, reason = acceptance.service.approval_projection_disposition(
            effect_id, "ENG-20"
        )
        assert action == "hold", unrelated
        assert "no newer intent is durable yet" in reason, unrelated

    assert _issue_updates(transport)[writes:] == []


# -- INFRA-415: a workflow-refused Linear transition retires -----------
#
# Six known production records (INFRA-284, 1ALL-2819, 3005, 3032, 3208,
# 3316) logged "return-to-lead projection recovery ... failed and will
# retry at the next recovery boundary: ValueError: Linear status
# transition Done -> In Development is not allowed" on EVERY
# ``merger-turn``/``submit-review`` call, forever: the issue's live
# Linear status had already reached the one true sink this workflow
# configures (``Done`` carries no outgoing transition at all), so no
# amount of retrying could ever move it back to ``In Development`` for a
# rework return. ``_execute_projection_under_claim`` now proves that with
# the identical ``_legal_status_path`` walk the post-merge applier
# already uses, and retires the obligation instead.
#
# The check lives in ``_execute_projection_under_claim`` itself, not in
# a return-family-only wrapper, so it is FAMILY-WIDE: every lifecycle
# projection that crosses this one shared boundary -- approval included
# -- is covered. An approval's ``Review`` target is exactly as
# unreachable from a live ``Done`` status as the return family's ``In
# Development`` target (``Done`` has no outgoing transition at all,
# full stop, regardless of which target a caller was asking for), so
# leaving the approval path unretired would just be the identical bug
# under a different effect-id prefix. Scoping the check to a
# ``corrections``/``qa-rejected`` prefix was considered and rejected: it
# would be a second, narrower copy of the exact same judgment
# ``_legal_status_path`` already makes generically, for no discernible
# safety gain (see ``test_a_workflow_refused_approval_retires_family_wide``
# below for the approval-family proof, including that an ordinarily
# REACHABLE approval is completely unaffected).


def _reset_effect_to_pending(acceptance: Acceptance, effect_id: str) -> None:
    """Simulate a stale pre-fix record: a durable pending obligation that
    already exists, exactly as the six known production rows do."""

    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET state = 'pending', "
            "response_json = NULL, claim_owner = NULL, "
            "claim_expires_at = NULL WHERE effect_id = ?",
            (effect_id,),
        )


@pytest.mark.asyncio
async def test_a_workflow_refused_return_retires_instead_of_retrying_forever(
    acceptance: Acceptance,
) -> None:
    """Entry point: ``ReviewService.reject_from_qa`` -- the exact service
    method the ``qa_reject`` hermes-command intent composes with no extra
    logic in between. A merged, ``Done`` issue found defective by QA is
    durably returned to the lead (the review flips ``qa_rejected``, the
    queue flips ``in_development``) even though Linear's own workflow
    refuses the ``Done -> In Development`` projection that would mirror
    it: the durable half is never blocked on the projection, and the
    refused projection retires with a journaled reason instead of raising
    or being left pending to retry forever."""

    transport = _claimed_transport(acceptance, "ENG-9")
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert acceptance.queue.get("ENG-9").state is IssueState.DONE
    # The post-merge hop walk already proved the issue's live Linear
    # status is Done (the identical machinery, unaffected by this fix).
    assert transport.state_id_of("ENG-9") == "state-done"
    writes = len(_issue_updates(transport))

    rejection = await acceptance.service.reject_from_qa(
        "ENG-9", reason="qa found a defect", evidence="trace"
    )

    # The durable return is unconditional: no exception escaped, the
    # review and queue both moved.
    assert rejection.state == "qa_rejected"
    record = acceptance.database.execute(
        "SELECT state FROM reviews WHERE review_id = ?", (outcome.review_id,)
    ).fetchone()
    assert record["state"] == "qa_rejected"
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT

    effect_id = f"linear:ENG-9:qa-rejected:{outcome.review_id}"
    row = _effect_row(acceptance, effect_id)
    assert row is not None
    assert row["state"] == "completed"
    assert row["response"]["retired"] is True
    assert "Done" in row["response"]["reason"]
    assert "In Development" in row["response"]["reason"]
    assert row["claim_owner"] is None
    # Zero writes: the refused projection never touched Linear.
    assert _issue_updates(transport)[writes:] == []
    assert transport.state_id_of("ENG-9") == "state-done"

    # -- the supported clearing path: a stale pre-fix record, and running
    # it twice is harmless --
    _reset_effect_to_pending(acceptance, effect_id)
    assert _effect_row(acceptance, effect_id)["state"] == "pending"
    reads_before = len(transport.operations)

    # This is the exact recovery boundary ``merger-turn``, ``submit-
    # review`` and ``hermes merge-settle --project demo`` all ride
    # (``ReviewService.resume_settlements`` -> here, unconditionally).
    first_pass = await acceptance.service.reconcile_returned_projections("demo")
    assert first_pass == (effect_id,)
    row = _effect_row(acceptance, effect_id)
    assert row["state"] == "completed"
    assert row["response"]["retired"] is True

    second_pass = await acceptance.service.reconcile_returned_projections("demo")
    assert second_pass == ()
    # An already-retired row short-circuits before any live Linear call:
    # no second read, and certainly no second write.
    assert len(transport.operations) == reads_before + 1
    assert _issue_updates(transport)[writes:] == []


@pytest.mark.asyncio
async def test_a_legally_reachable_return_still_projects_normally(
    acceptance: Acceptance,
) -> None:
    """Regression guard: an ORDINARY return -- the live current status is
    ``QA`` or ``Review``, both a direct legal single hop from ``In
    Development`` -- is completely unaffected by the new terminal-refusal
    check. It still writes Linear exactly as before, and is never
    retired."""

    transport = _claimed_transport(acceptance, "ENG-9")
    outcome = await acceptance.submit(
        "ENG-9", sha=GOOD, qa_origin="ryan_assigned"
    )
    assert outcome.state == "merged"
    assert transport.state_id_of("ENG-9") == "state-qa"

    rejection = await acceptance.service.reject_from_qa(
        "ENG-9", reason="qa found a defect", evidence="trace"
    )

    assert rejection.state == "qa_rejected"
    effect_id = f"linear:ENG-9:qa-rejected:{outcome.review_id}"
    row = _effect_row(acceptance, effect_id)
    assert row is not None
    assert row["state"] == "completed"
    assert row["response"].get("retired") is not True
    assert transport.state_id_of("ENG-9") == "state-development"


def _wire_done_linear(acceptance: Acceptance) -> Any:
    """Compose the REAL ``LinearClient`` -- the production projector, not
    a recording double -- over the issue's real ``Done`` workflow state:
    the one true sink this configured workflow gives no outgoing
    transition at all, from which EVERY forward target (not just ``In
    Development``) is permanently unreachable."""

    from hermes_orchestrator.linear import ExternalEffectStore, LinearClient
    from tests.test_linear import RecordingLinearTransport

    transport = RecordingLinearTransport()
    transport.issue(
        status="Done",
        state_id="state-done",
        assignee_id="user-operator",
        revision="done-r1",
        state_type="completed",
    )
    acceptance.service._linear = LinearClient(
        transport=transport,
        effects=ExternalEffectStore(acceptance.database),
        status_ids={
            "Todo": "state-todo",
            "In Development": "state-development",
            "Review": "state-review",
            "QA": "state-qa",
            "Done": "state-done",
        },
        assignee_ids={"operator": "user-operator", "ryan": "user-ryan"},
        expected_team_id="team-engineering",
    )
    return transport


@pytest.mark.asyncio
async def test_a_workflow_refused_approval_retires_family_wide(
    acceptance: Acceptance,
) -> None:
    """Critique on 7573b6bf: the terminal-refusal check in
    ``_execute_projection_under_claim`` is FAMILY-WIDE, not scoped to
    the return-to-lead family by effect-id prefix -- it is the shared
    boundary every lifecycle projection crosses, so the approval family
    is covered by the identical judgment.

    Entry point: ``ReviewService.record_verdict`` -- the production
    method ``MergerTurnService``'s atomic rework settlement calls
    directly (see its own docstring), and the one ``complete_review``
    (the ordinary ``submit_review`` merge path) calls internally for
    every verdict -- for a FRESH approved verdict on an issue whose live
    Linear status is already ``Done``. The approval's ``Review`` target
    is exactly as unreachable from ``Done`` as the return family's ``In
    Development`` target: retires with the identical visible marker, and
    a replay makes no Linear call. A companion case on a second, distinct
    issue proves a REACHABLE approval (``In Development -> Review``) is
    completely unaffected."""

    transport = _wire_done_linear(acceptance)
    admitted = _admit_directly(
        acceptance,
        issue_id="ENG-30",
        sha=GOOD,
        branch="feature/eng-30",
        event_id="evt-30",
    )
    binding = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-30", reviewed_sha=GOOD
    )
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": "feature/eng-30",
                "reviewed_sha": GOOD,
                "packets": [],
            }
        ),
        expected=binding,
    ).with_pr_number(21)

    record = await acceptance.service.record_verdict(admitted, "ENG-30", verdict)

    assert record.state == "approved"
    effect_id = approval_projection_effect_id("ENG-30", record.review_id)
    row = _effect_row(acceptance, effect_id)
    assert row is not None
    assert row["state"] == "completed"
    # The identical visible marker the return family retires with.
    assert row["response"]["retired"] is True
    assert "Done" in row["response"]["reason"]
    assert "Review" in row["response"]["reason"]
    assert row["claim_owner"] is None
    assert _issue_updates(transport) == []

    # A replay makes no Linear call: already retired, short-circuits
    # before the first live read.
    reads_before = len(transport.operations)
    replayed = await acceptance.service.reconcile_returned_projections("demo")
    assert replayed == ()
    assert len(transport.operations) == reads_before
    assert _issue_updates(transport) == []

    # -- companion case, a second distinct issue: a REACHABLE approval
    # (In Development -> Review, a direct legal hop) still projects
    # normally and is never retired --
    reachable_transport = _claimed_transport(acceptance, "ENG-31")
    reachable_admitted = _admit_directly(
        acceptance,
        issue_id="ENG-31",
        sha=THIRD,
        branch="feature/eng-31",
        event_id="evt-31",
    )
    reachable_binding = VerdictBinding(
        repository=REPOSITORY, branch="feature/eng-31", reviewed_sha=THIRD
    )
    reachable_verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": "feature/eng-31",
                "reviewed_sha": THIRD,
                "packets": [],
            }
        ),
        expected=reachable_binding,
    ).with_pr_number(22)

    reachable_record = await acceptance.service.record_verdict(
        reachable_admitted, "ENG-31", reachable_verdict
    )

    assert reachable_record.state == "approved"
    reachable_effect_id = approval_projection_effect_id(
        "ENG-31", reachable_record.review_id
    )
    reachable_row = _effect_row(acceptance, reachable_effect_id)
    assert reachable_row is not None
    assert reachable_row["state"] == "completed"
    assert reachable_row["response"].get("retired") is not True
    assert reachable_transport.state_id_of("ENG-31") == "state-review"


@pytest.mark.asyncio
async def test_a_review_shaped_effect_without_a_valid_review_is_refused(
    acceptance: Acceptance,
) -> None:
    """Packet 2, required test 3. A review-SHAPED effect id is not proof
    by its shape: the review it names must exist, belong to this exact
    project and issue, and be strictly later. Each failure leaves the old
    approval pending with zero writes."""

    effect_id, stale_review_id = await _stale_approval(acceptance)
    transport = acceptance.service._linear._transport
    writes = len(_issue_updates(transport))

    # (a) the named review does not exist at all.
    _journal_effect(
        acceptance,
        "linear:ENG-20:review:review:demo:ghost",
        "ENG-20",
        "Review",
        completed=True,
    )
    # (b) cross-PROJECT: a real later review row in another project.
    _seed_later_review(
        acceptance, review_id="review:other:evt-x", project_key="other"
    )
    _journal_effect(
        acceptance,
        "linear:ENG-20:review:review:other:evt-x",
        "ENG-20",
        "Review",
        completed=True,
    )
    # (c) cross-ISSUE: a real later review row for a different issue.
    _seed_later_review(
        acceptance,
        review_id="review:demo:evt-other-issue",
        issue_id="ENG-77",
        state="merged",
    )
    _journal_effect(
        acceptance,
        "linear:ENG-20:review:review:demo:evt-other-issue",
        "ENG-20",
        "Review",
        completed=True,
    )
    # (d) NOT later: a real same-project/same-issue review recorded BEFORE
    #     the stale one.
    _seed_later_review(
        acceptance,
        review_id="review:demo:evt-earlier",
        created_at="1999-01-01T00:00:00+00:00",
        recorded_event=False,
    )
    _journal_effect(
        acceptance,
        approval_projection_effect_id("ENG-20", "review:demo:evt-earlier"),
        "ENG-20",
        "Review",
        completed=True,
    )

    assert effect_id not in await acceptance.service.reconcile_returned_projections(
        "demo"
    )

    row = _effect_row(acceptance, effect_id)
    assert row["state"] == "pending"
    assert row["response"] is None
    assert acceptance.service.approval_projection_disposition(
        effect_id, "ENG-20"
    )[0] == "hold"
    assert acceptance.service._newer_review_projection(
        "ENG-20", stale_review_id
    ) is None
    # Nothing was written for THIS issue by any of the four decoys.
    assert _issue_updates(transport)[writes:] == []


# --- INFRA-364: ci-repair custody as a live custody target for the review
# side -- fence, founding binding, ``_drive_merge`` and settlement. ---------
#
# PR2's real shape: aggregate #3605 settles with a stacked member while its
# founding merge's CI lineage follows a ``successful_successor`` binding to
# a terminal that is still ``unresolved``. Corrective pull request #3615 is
# independently reviewed and bound through the REAL ``CiRepairCustody.begin``
# (see ``tests/test_ci_repair_custody.py`` for that binding's own contract,
# including the Merger-identity and approving-review proofs Sol correction
# fa9b964 added). Everything below proves the REVIEW side -- the fence,
# the founding binding, ``_drive_merge`` and settlement -- operates on that
# live custody row with the SAME guarantees the aggregate row has, entirely
# through the production ``ReviewService`` methods the real Merger drives.
#
# NOTE on sequencing (coordinator finding, 2026-09-17): ``begin`` now
# requires an INDEPENDENT review already ``approved`` (``merge_sha IS
# NULL``) for the corrective PR's exact live head to exist BEFORE it will
# bind anything. That review is recorded here through
# ``ReviewService.record_verdict`` -- never ``complete_review`` -- exactly
# because ``complete_review`` would immediately try to drive an ordinary
# merge of the corrective branch: at the moment that review is approved, no
# live custody/aggregate target names pull request #3615 yet (``begin`` has
# not run), so ``_aggregate_settlement_fence`` returns ``None`` and nothing
# would fence it. ``review_holds.py``'s ``ReviewHolds`` does NOT cover this:
# it gates WAKE ADMISSION ordering between two DIFFERENT issues behind a
# live prerequisite, before any review verdict exists, never the
# merge-driving continuation of a review that is already ``approved``. No
# other existing primitive in ``reviews.py`` suppresses ``complete_review``'s
# merge-drive for an approved review with no live custody/aggregate target.
# ``record_verdict`` already persists the verdict without ever invoking
# ``merge_approved`` (see ``complete_review``'s own body, which calls
# ``record_verdict`` and only conditionally continues), so calling it alone
# for this one verdict is the existing, unmodified primitive that satisfies
# ``begin``'s precondition without inventing a new review state or
# mutation -- this is a production ORCHESTRATION decision (which entry
# point a Merger session calls for an ad-hoc corrective-PR review), not a
# ``reviews.py``/``review_intake.py`` code gap, so nothing was changed here
# for it; see the final report for the full finding.

REPAIR_AGGREGATE_PR = 3605
REPAIR_AGGREGATE_BRANCH = "feature/1ALL-3276"
REPAIR_PR = 3615
REPAIR_BRANCH = "feature/1all-3283"
REPAIR_STACK_BRANCH = "feature/dscr-repair-member"
REPAIR_DESIGNATION_REV = 1


def _repair_sha(prefix: str) -> str:
    """A stable, distinct 40-character LOWERCASE HEX sha for ``prefix`` --
    ``parse_verdict``'s ``SHA_PATTERN`` requires genuine hex, unlike the
    looser fixtures ``tests/test_merge.py``'s own ``_repair_sha`` feeds
    only to a faked ``PullRequest``/raw ledger row."""

    return hashlib.sha1(prefix.encode("utf-8")).hexdigest()


REPAIR_ORIGIN_SHA = _repair_sha("rorigin")
REPAIR_SUCCESSOR_SHA = _repair_sha("rsuccessor")
REPAIR_HEAD = _repair_sha("rhead")
REPAIR_MEMBER_CANDIDATE = _repair_sha("rmembercand")


def _seed_repair_aggregate(acceptance: Acceptance) -> None:
    """The PR2 shape: a settling #3605 whose founding merge's lineage
    follows a ``successful_successor`` to an ``unresolved`` terminal --
    exactly what ``CiRepairCustody.begin`` requires before it will bind a
    corrective pull request. Copied (not imported) from
    ``tests/test_merge.py``'s own
    ``_seed_settling_aggregate_with_repair_lineage``, per this file's
    local-seeding convention."""

    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "designation_revision, designated_at, designated_by, state, "
            "updated_at, landed_merge_sha, landed_combined_head_sha, "
            "landed_relation) VALUES ('demo', ?, ?, ?, 'main', ?, 1, ?, "
            "'2026-09-10T00:00:00+00:00', 'operator', 'settling', "
            "'2026-09-10T00:00:00+00:00', ?, ?, 'reviewed_tree_equivalent')",
            (
                REPOSITORY,
                REPAIR_AGGREGATE_PR,
                REPAIR_AGGREGATE_BRANCH,
                REPAIR_ORIGIN_SHA,
                REPAIR_DESIGNATION_REV,
                REPAIR_ORIGIN_SHA,
                REPAIR_ORIGIN_SHA,
            ),
        )
        binding = json.dumps(
            {"kind": "successful_successor", "merge_sha": REPAIR_SUCCESSOR_SHA},
            sort_keys=True,
            separators=(",", ":"),
        )
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES ('demo', ?, "
            "?, ?, 'main', ?, ?, 'corrected', NULL, NULL, ?, ?, ?)",
            (
                REPAIR_ORIGIN_SHA,
                REPOSITORY,
                REPAIR_AGGREGATE_PR,
                _repair_sha("rorigincand"),
                REPAIR_AGGREGATE_BRANCH,
                binding,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, "
            "repository, pr_number, integration_branch, candidate_sha, "
            "candidate_branch, state, reason, packet_json, "
            "correction_json, recorded_at, updated_at) VALUES ('demo', ?, "
            "?, 9999, 'main', ?, 'feature/repair-successor-attempt', "
            "'unresolved', NULL, NULL, NULL, ?, ?)",
            (
                REPAIR_SUCCESSOR_SHA,
                REPOSITORY,
                _repair_sha("rsuccessorcand"),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


async def _admit_repair_founder(acceptance: Acceptance) -> Any:
    """Record the independent APPROVED review of the corrective PR's own
    head that ``CiRepairCustody.begin`` requires to exist BEFORE it will
    bind anything -- through the real ``ReviewService.record_verdict``,
    never ``complete_review`` (see the module note above)."""

    acceptance.github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR,
        repository=REPOSITORY,
        head_ref=REPAIR_BRANCH,
        head_sha=REPAIR_HEAD,
        base_ref="main",
    )
    admitted = _admit_directly(
        acceptance,
        issue_id="ENG-3615",
        sha=REPAIR_HEAD,
        branch=REPAIR_BRANCH,
        event_id="evt-repair-founder",
    )
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": REPAIR_BRANCH,
                "reviewed_sha": REPAIR_HEAD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY, branch=REPAIR_BRANCH, reviewed_sha=REPAIR_HEAD
        ),
    ).with_pr_number(REPAIR_PR)
    return await acceptance.service.record_verdict(admitted, "ENG-3615", verdict)


class _NeverCalledStatus:
    """A CI status port: ``CiRepairCustody.begin``/``.abandon`` must never
    query CI. Copied from ``tests/test_ci_repair_custody.py``'s own
    ``FakeStatusPort`` shape."""

    def check(self, project_slug: str, branch: str, merge_sha: str) -> Any:
        raise AssertionError("ci_repair_custody must never query CI")


def _repair_custody_service(acceptance: Acceptance) -> CiRepairCustody:
    window = CiWindow(
        database=acceptance.database, status=_NeverCalledStatus(), now=lambda: NOW
    )
    return CiRepairCustody(
        projects=PROJECTS,
        github=acceptance.github,
        database=acceptance.database,
        window=window,
        now=lambda: NOW,
    )


def _begin_repair_custody(acceptance: Acceptance) -> Any:
    """Bind #3615 through the REAL ``CiRepairCustody.begin``, on the SAME
    database the approving review above just committed to."""

    return _repair_custody_service(acceptance).begin(
        "demo",
        REPAIR_PR,
        expected_head=REPAIR_HEAD,
        aggregate_pr_number=REPAIR_AGGREGATE_PR,
        expected_aggregate_designation_revision=REPAIR_DESIGNATION_REV,
        unresolved_merge_sha=REPAIR_SUCCESSOR_SHA,
        expected_merger_thread_id="thr_stored",
        expected_merger_generation=1,
        by="merger",
    )


async def _repair_target(acceptance: Acceptance) -> tuple[Any, Any]:
    """Seed the settling aggregate + unresolved lineage, record the
    independent approving review of the corrective PR's own head, and
    bind it through the real ``CiRepairCustody.begin``. Returns
    ``(custody_record, founder_review_record)``: the live custody row
    (state ``'accepting'``, ``founding_review_id`` already bound to the
    review just recorded) and that review's own record."""

    _seed_repair_aggregate(acceptance)
    founder_record = await _admit_repair_founder(acceptance)
    assert founder_record.state == "approved"
    custody = _begin_repair_custody(acceptance)
    assert custody.state == "accepting"
    assert custody.founding_review_id == founder_record.review_id
    assert custody.founding_candidate_sha == REPAIR_HEAD
    return custody, founder_record


def _finalize_repair(acceptance: Acceptance, custody: Any) -> None:
    coordinator = AggregatePrCoordinator(
        projects=PROJECTS,
        github=acceptance.github,
        git=acceptance.git,
        database=acceptance.database,
        now=lambda: NOW,
    )
    coordinator.finalize(
        "demo", pr_number=REPAIR_PR, expected_revision=custody.revision
    )


# -- (a) fence -----------------------------------------------------------


@pytest.mark.asyncio
async def test_repair_founder_is_fenced_while_accepting(
    acceptance: Acceptance,
) -> None:
    """The bound founder of a repair row that is still ``'accepting'`` is
    deferred with :data:`AGGREGATE_ACCEPTING` -- the identical fence and
    identical wording an aggregate founder gets -- and nothing is merged
    or written."""

    custody, founder = await _repair_target(acceptance)

    outcome = await acceptance.service.merge_approved(founder.review_id)

    assert outcome.state == "deferred"
    assert outcome.reason == AGGREGATE_ACCEPTING
    assert acceptance.github.merge_calls == []
    row = acceptance.database.execute(
        "SELECT state, custody_revision FROM ci_repair_custody WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["state"] == "accepting"
    assert row["custody_revision"] == custody.custody_revision


@pytest.mark.asyncio
async def test_repair_non_member_review_is_refused_non_member(
    acceptance: Acceptance,
) -> None:
    """A review that targets the same repair pull request but is
    neither its bound founder nor a stack member is refused
    :data:`AGGREGATE_NON_MEMBER`, with zero writes and zero merges."""

    _custody, founder = await _repair_target(acceptance)
    other_sha = _repair_sha("rcorrected")
    other_branch = "feature/1all-3283-corrected"
    admitted = _admit_directly(
        acceptance,
        issue_id="ENG-3615-other",
        sha=other_sha,
        branch=other_branch,
        event_id="evt-repair-other",
    )
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": other_branch,
                "reviewed_sha": other_sha,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY, branch=other_branch, reviewed_sha=other_sha
        ),
    ).with_pr_number(REPAIR_PR)
    other_record = await acceptance.service.record_verdict(
        admitted, "ENG-3615-other", verdict
    )

    outcome = await acceptance.service.merge_approved(other_record.review_id)

    assert outcome.state == "deferred"
    assert outcome.reason == AGGREGATE_NON_MEMBER
    assert acceptance.github.merge_calls == []
    row = acceptance.database.execute(
        "SELECT founding_review_id FROM ci_repair_custody WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["founding_review_id"] == founder.review_id


@pytest.mark.asyncio
async def test_repair_stack_member_is_left_to_the_stack_fence(
    acceptance: Acceptance,
) -> None:
    """A candidate admitted as a stack member of the repair row is
    deferred :data:`STACK_MEMBER_FENCED` -- the ordinary
    ``FENCED_STACK_STATES`` fence, never :data:`AGGREGATE_NON_MEMBER` --
    exactly as an aggregate stack member is."""

    custody, _founder = await _repair_target(acceptance)
    member_admitted = _admit_directly(
        acceptance,
        issue_id="ENG-3615-member",
        sha=REPAIR_MEMBER_CANDIDATE,
        branch=REPAIR_STACK_BRANCH,
        event_id="evt-repair-member",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=REPAIR_PR,
            aggregate_revision=custody.custody_revision,
            aggregate_head_sha=REPAIR_HEAD,
            repository=REPOSITORY,
            branch=REPAIR_BRANCH,
        ),
    )
    verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": REPAIR_STACK_BRANCH,
                "reviewed_sha": REPAIR_MEMBER_CANDIDATE,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY,
            branch=REPAIR_STACK_BRANCH,
            reviewed_sha=REPAIR_MEMBER_CANDIDATE,
        ),
    ).with_pr_number(REPAIR_PR)
    member_record = await acceptance.service.record_verdict(
        member_admitted, "ENG-3615-member", verdict
    )
    assert member_record.stack_state == "pending"
    assert member_record.aggregate_pr_number == REPAIR_PR
    assert member_record.aggregate_revision == custody.custody_revision

    outcome = await acceptance.service.merge_approved(member_record.review_id)

    assert outcome.state == "deferred"
    assert outcome.reason == STACK_MEMBER_FENCED
    assert acceptance.github.merge_calls == []


# -- (b) founding binding --------------------------------------------------


@pytest.mark.asyncio
async def test_repair_founding_review_id_bound_at_begin_is_never_overwritten(
    acceptance: Acceptance,
) -> None:
    """``CiRepairCustody.begin`` (Sol correction fa9b964) now binds
    ``founding_review_id`` directly, from the pre-existing approving
    review, so ``record_verdict_in``'s mirrored UPDATE
    (``founding_review_id IS NULL AND founding_candidate_sha = ?``) is a
    permanent no-op for a repair row: its predicate never matches once
    the row exists. Proven here two ways: the id is already bound the
    moment ``begin`` returns, and a LATER ordinary review of the exact
    same head/PR (the one shape whose ``reviewed_sha`` would satisfy the
    UPDATE's other predicate half) never rebinds it."""

    custody, founder = await _repair_target(acceptance)
    assert custody.founding_review_id == founder.review_id

    later_admitted = _admit_directly(
        acceptance,
        issue_id="ENG-3615-replay",
        sha=REPAIR_HEAD,
        branch=REPAIR_BRANCH,
        event_id="evt-repair-replay",
    )
    later_verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": REPAIR_BRANCH,
                "reviewed_sha": REPAIR_HEAD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY, branch=REPAIR_BRANCH, reviewed_sha=REPAIR_HEAD
        ),
    ).with_pr_number(REPAIR_PR)
    later = await acceptance.service.record_verdict(
        later_admitted, "ENG-3615-replay", later_verdict
    )
    assert later.review_id != founder.review_id

    row = acceptance.database.execute(
        "SELECT founding_review_id FROM ci_repair_custody WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["founding_review_id"] == founder.review_id


# -- (c) drive_merge --------------------------------------------------------


@pytest.mark.asyncio
async def test_repair_founder_merges_once_finalized_with_a_proven_gate(
    acceptance: Acceptance,
) -> None:
    """Once finalized, the bound founder merges exactly like the
    aggregate founder -- combined-head substitution, the SAME
    ``AggregateMergeGate`` prove/consume routed to the repair target via
    ``merge._gate_target_row`` -- and the landing is recorded on the
    repair row (``landed_merge_sha``/``landed_combined_head_sha``/
    ``landed_relation``) WITHOUT double-recording the corrective merge
    sha in ``ci_merge_ledger``: that row is left for the existing
    ``ci-repair-merged`` operation to insert."""

    custody, founder = await _repair_target(acceptance)
    _finalize_repair(acceptance, custody)
    acceptance.ci.results[REPAIR_HEAD] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    merge_sha = merge_sha_for(REPAIR_HEAD)
    acceptance.github.merge_result = MergeResult(merge_sha, already_merged=False)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(REPAIR_HEAD, merge_sha)] = True

    outcome = await acceptance.service.merge_approved(founder.review_id)

    assert outcome.state == "merged"
    assert outcome.merge_sha == merge_sha
    assert len(acceptance.github.merge_calls) == 1
    row = acceptance.database.execute(
        "SELECT state, landed_merge_sha, landed_combined_head_sha, "
        "landed_relation FROM ci_repair_custody WHERE project_key = "
        "'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    # Never the repair table's own transition to settle/consume -- only
    # ``CiRepairCustody.consume_landed_in`` (ci-repair-merged) owns that.
    assert row["state"] == "finalizing"
    assert row["landed_merge_sha"] == merge_sha
    assert row["landed_combined_head_sha"] == REPAIR_HEAD
    assert row["landed_relation"] is not None
    assert (
        acceptance.database.execute(
            "SELECT 1 FROM ci_merge_ledger WHERE project_key = 'demo' "
            "AND merge_sha = ?",
            (merge_sha,),
        ).fetchone()
        is None
    )


@pytest.mark.asyncio
async def test_repair_founder_crash_before_receipt_reconciles_without_a_duplicate_merge(
    acceptance: Acceptance,
) -> None:
    """INFRA-375 correction da7d3bf4: drive the repair-custody founder
    through the REAL production ``AggregateMergeGate.prove``/``.consume``
    cycle inside ``ReviewService.merge_approved`` -- the GitHub merge call
    actually happens -- then simulate a crash BEFORE
    ``AggregateMergeGate.record_receipt`` runs (the intent is left stuck
    ``'merging'``). The ONE supported recovery is
    ``ReviewService._reconcile_landed_founding_merge``: it finds the SAME
    live intent bound to this exact combined head via
    ``AggregateMergeGate.live_intent`` and records the receipt on it --
    issuing ZERO further GitHub merge calls -- then
    ``ReviewService._settle_proven`` records the landing on the LIVE
    ``ci_repair_custody`` row exactly as an uninterrupted merge would. A
    fresh ``CiRepairCustody.consume_landed_in`` (what ``ci-repair-merged``
    calls) then finds the genuinely ``'landed'`` intent -- now correctly
    bound to this custody attempt's own ``custody_id`` (migration 0119)
    -- and consumes it exactly once; its replay writes nothing."""

    custody, founder = await _repair_target(acceptance)
    _finalize_repair(acceptance, custody)
    acceptance.ci.results[REPAIR_HEAD] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    merge_sha = merge_sha_for(REPAIR_HEAD)
    acceptance.github.merge_result = MergeResult(merge_sha, already_merged=False)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(REPAIR_HEAD, merge_sha)] = True

    # Crash simulation: the real GitHub merge call is allowed to run (it
    # is what ``AggregateMergeGate.consume`` immediately precedes), but
    # ``record_receipt`` -- the very next statement in ``_drive_merge``'s
    # gated success path -- is intercepted, its exact arguments captured,
    # and made to raise instead of writing. The intent is left ``'merging'``.
    captured: dict[str, Any] = {}
    real_record_receipt = acceptance.service._merge_gate.record_receipt

    def crashing_record_receipt(
        intent: Any, *, merge_sha: str, relation: str | None = None, **kwargs: Any
    ) -> bool:
        captured["merge_sha"] = merge_sha
        captured["relation"] = relation
        raise RuntimeError("simulated crash before the receipt was recorded")

    acceptance.service._merge_gate.record_receipt = crashing_record_receipt
    try:
        with pytest.raises(RuntimeError, match="simulated crash"):
            await acceptance.service.merge_approved(founder.review_id)
    finally:
        acceptance.service._merge_gate.record_receipt = real_record_receipt

    assert len(acceptance.github.merge_calls) == 1
    intent_row = acceptance.database.execute(
        "SELECT state, custody_id FROM aggregate_merge_intents WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert intent_row["state"] == "merging"
    custody_row = acceptance.database.execute(
        "SELECT custody_id FROM ci_repair_custody WHERE project_key = "
        "'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert intent_row["custody_id"] == custody_row["custody_id"]
    # The review's own settlement never ran (the crash preceded it).
    record = acceptance.service._get(founder.review_id)
    assert record.state == "approved"

    # The ORDINARY review-settlement reconciliation path -- never a blind
    # retry of the merge itself.
    project = acceptance.service._projects["demo"]
    proven = ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=REPAIR_PR,
        candidate_sha=REPAIR_HEAD,
        candidate_branch=REPAIR_BRANCH,
        merge_sha=captured["merge_sha"],
        integration_branch="main",
        relation=captured["relation"],
    )
    gated = await acceptance.service._reconcile_landed_founding_merge(
        record,
        project,
        proven,
        is_founding_review=True,
        combined_head_sha=REPAIR_HEAD,
    )
    assert gated is True
    # No second GitHub merge call: the reconciliation only records the
    # receipt on the intent that already proved the boundary was crossed.
    assert len(acceptance.github.merge_calls) == 1
    landed_intent_row = acceptance.database.execute(
        "SELECT state, merge_sha, custody_id FROM aggregate_merge_intents "
        "WHERE project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert landed_intent_row["state"] == "landed"
    assert landed_intent_row["merge_sha"] == merge_sha
    assert landed_intent_row["custody_id"] == custody_row["custody_id"]

    outcome = await acceptance.service._settle_proven(
        record,
        proven,
        reason="reconciled after a crash before the receipt",
        gated=gated,
        is_repair_founder=True,
    )
    assert outcome.state == "merged"
    landing_row = acceptance.database.execute(
        "SELECT landed_merge_sha, landed_combined_head_sha FROM "
        "ci_repair_custody WHERE project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert landing_row["landed_merge_sha"] == merge_sha
    assert landing_row["landed_combined_head_sha"] == REPAIR_HEAD

    # A fresh ``ci-repair-merged`` (``CiRepairCustody.consume_landed_in``)
    # now finds the genuinely landed, correctly-bound intent and consumes
    # custody exactly once.
    custody_service = _repair_custody_service(acceptance)
    corrective = ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=REPAIR_PR,
        candidate_sha=REPAIR_HEAD,
        candidate_branch=REPAIR_BRANCH,
        merge_sha=merge_sha,
        integration_branch="main",
        relation=captured["relation"],
    )
    with acceptance.database.transaction() as connection:
        consumed = custody_service.consume_landed_in(
            connection, "demo", corrective=corrective
        )
    assert consumed.state == "consumed"
    assert consumed.replayed is False
    before_replay_custody = acceptance.database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    before_replay_row = tuple(before_replay_custody) if before_replay_custody else None

    # Exact replay writes nothing further.
    with acceptance.database.transaction() as connection:
        replayed = custody_service.consume_landed_in(
            connection, "demo", corrective=corrective
        )
    assert replayed.replayed is True
    after_replay_custody = acceptance.database.execute(
        "SELECT * FROM ci_repair_custody WHERE project_key = 'demo' AND "
        "pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert (
        tuple(after_replay_custody) if after_replay_custody else None
    ) == before_replay_row


@pytest.mark.asyncio
async def test_repair_founder_refuses_while_ci_is_pending_with_zero_writes(
    acceptance: Acceptance,
) -> None:
    """A finalized repair founder with no configured obligation evidence
    yet (the ``FakeStatusPort`` default 'nonterminal' -> pending) is
    deferred by the exact-head gate with zero GitHub merges and zero
    ledger/custody writes."""

    custody, founder = await _repair_target(acceptance)
    _finalize_repair(acceptance, custody)
    # No CI result registered for REPAIR_HEAD: pending.

    outcome = await acceptance.service.merge_approved(founder.review_id)

    assert outcome.state == "deferred"
    assert acceptance.github.merge_calls == []
    row = acceptance.database.execute(
        "SELECT landed_merge_sha FROM ci_repair_custody WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["landed_merge_sha"] is None
    # Unchanged: only the two seeded origin/successor rows -- no new
    # row for the repair founder's own (never-crossed) merge sha.
    assert acceptance.database.scalar(
        "SELECT COUNT(*) FROM ci_merge_ledger"
    ) == 2


@pytest.mark.asyncio
async def test_repair_founder_refuses_on_failed_ci_with_zero_writes(
    acceptance: Acceptance,
) -> None:
    """A finalized repair founder whose exact-head CI evidence is a
    genuine failure is refused (never merged), with zero writes to the
    repair row or the ledger."""

    custody, founder = await _repair_target(acceptance)
    _finalize_repair(acceptance, custody)
    acceptance.ci.results[REPAIR_HEAD] = CiCheck(
        outcome="failure", reason="a required workflow failed"
    )

    outcome = await acceptance.service.merge_approved(founder.review_id)

    assert outcome.state == "deferred"
    assert acceptance.github.merge_calls == []
    row = acceptance.database.execute(
        "SELECT landed_merge_sha FROM ci_repair_custody WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["landed_merge_sha"] is None
    # Unchanged: only the two seeded origin/successor rows -- no new
    # row for the repair founder's own (never-crossed) merge sha.
    assert acceptance.database.scalar(
        "SELECT COUNT(*) FROM ci_merge_ledger"
    ) == 2


@pytest.mark.asyncio
async def test_repair_founder_stales_on_live_head_drift_with_zero_merge(
    acceptance: Acceptance,
) -> None:
    """A finalized repair founder whose LIVE pull request head has moved
    since finalization is never merged, and nothing is recorded on the
    repair row."""

    custody, founder = await _repair_target(acceptance)
    _finalize_repair(acceptance, custody)
    acceptance.ci.results[REPAIR_HEAD] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    acceptance.github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR,
        repository=REPOSITORY,
        head_ref=REPAIR_BRANCH,
        head_sha=_repair_sha("rmoved"),
        base_ref="main",
    )

    outcome = await acceptance.service.merge_approved(founder.review_id)

    assert outcome.state != "merged"
    assert acceptance.github.merge_calls == []
    row = acceptance.database.execute(
        "SELECT landed_merge_sha, state FROM ci_repair_custody WHERE "
        "project_key = 'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["landed_merge_sha"] is None
    assert row["state"] == "finalizing"


# -- (d) settlement ---------------------------------------------------------


@pytest.mark.asyncio
async def test_repair_and_aggregate_members_converge_once_the_corrective_resolves(
    acceptance: Acceptance,
) -> None:
    """After the repair PR lands and its corrective merge is bound
    (``CiWindow.bind_custody_repair_in``, the existing ``ci-repair-merged``
    operation's own write) and that corrective's OWN CI resolves, BOTH
    the repair PR's stacked member and the ORIGINAL aggregate's stacked
    member integrate through ``reconcile_stacked_candidates`` -> the
    same ``settle_stacked_members``, and the ORIGINAL aggregate closes.
    While the corrective is unbound, or bound but not yet CI-resolved,
    nothing converges and the aggregate stays ``'settling'``."""

    custody, founder = await _repair_target(acceptance)
    _finalize_repair(acceptance, custody)
    acceptance.ci.results[REPAIR_HEAD] = CiCheck(
        outcome="success", reason="every workflow succeeded"
    )
    merge_sha = merge_sha_for(REPAIR_HEAD)
    acceptance.github.merge_result = MergeResult(merge_sha, already_merged=False)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(REPAIR_HEAD, merge_sha)] = True
    landed = await acceptance.service.merge_approved(founder.review_id)
    assert landed.state == "merged"

    repair_member_admitted = _admit_directly(
        acceptance,
        issue_id="ENG-3615-rm",
        sha=REPAIR_MEMBER_CANDIDATE,
        branch=REPAIR_STACK_BRANCH,
        event_id="evt-repair-rm",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=REPAIR_PR,
            aggregate_revision=custody.custody_revision,
            aggregate_head_sha=REPAIR_HEAD,
            repository=REPOSITORY,
            branch=REPAIR_BRANCH,
        ),
    )
    repair_member_record = await acceptance.service.record_verdict(
        repair_member_admitted,
        "ENG-3615-rm",
        parse_verdict(
            json.dumps(
                {
                    "verdict": "approved",
                    "repository": REPOSITORY,
                    "branch": REPAIR_STACK_BRANCH,
                    "reviewed_sha": REPAIR_MEMBER_CANDIDATE,
                    "packets": [],
                }
            ),
            expected=VerdictBinding(
                repository=REPOSITORY,
                branch=REPAIR_STACK_BRANCH,
                reviewed_sha=REPAIR_MEMBER_CANDIDATE,
            ),
        ).with_pr_number(REPAIR_PR),
    )

    agg_member_candidate = _repair_sha("raggmember")
    agg_member_branch = "feature/eng-agg-member"
    agg_member_admitted = _admit_directly(
        acceptance,
        issue_id="ENG-3605-am",
        sha=agg_member_candidate,
        branch=agg_member_branch,
        event_id="evt-agg-am",
        stack_binding=StackAdmissionBinding(
            aggregate_pr_number=REPAIR_AGGREGATE_PR,
            aggregate_revision=REPAIR_DESIGNATION_REV,
            aggregate_head_sha=REPAIR_ORIGIN_SHA,
            repository=REPOSITORY,
            branch=REPAIR_AGGREGATE_BRANCH,
        ),
    )
    agg_member_record = await acceptance.service.record_verdict(
        agg_member_admitted,
        "ENG-3605-am",
        parse_verdict(
            json.dumps(
                {
                    "verdict": "approved",
                    "repository": REPOSITORY,
                    "branch": agg_member_branch,
                    "reviewed_sha": agg_member_candidate,
                    "packets": [],
                }
            ),
            expected=VerdictBinding(
                repository=REPOSITORY,
                branch=agg_member_branch,
                reviewed_sha=agg_member_candidate,
            ),
        ).with_pr_number(REPAIR_AGGREGATE_PR),
    )

    founding_agg_review_id = "review:demo:evt-agg-founder"
    with acceptance.database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, "
            "position, incorporation_kind, state, "
            "stacked_at, updated_at) VALUES ('demo', ?, ?, 'ENG-3615-rm', "
            "?, ?, 0, 'ancestor', 'stacked', ?, ?)",
            (
                REPAIR_PR,
                REPAIR_MEMBER_CANDIDATE,
                repair_member_record.review_id,
                REPAIR_HEAD,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "UPDATE reviews SET stack_state = 'stacked' WHERE review_id = ?",
            (repair_member_record.review_id,),
        )
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, "
            "position, incorporation_kind, state, "
            "stacked_at, updated_at) VALUES ('demo', ?, ?, 'ENG-3605-am', "
            "?, ?, 0, 'ancestor', 'stacked', ?, ?)",
            (
                REPAIR_AGGREGATE_PR,
                agg_member_candidate,
                agg_member_record.review_id,
                REPAIR_ORIGIN_SHA,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "UPDATE reviews SET stack_state = 'stacked' WHERE review_id = ?",
            (agg_member_record.review_id,),
        )
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, merge_sha, reason, projection_json, created_at, "
            "updated_at) VALUES (?, 'demo', 'ENG-3605', 'evt-agg-founder', "
            "?, ?, ?, ?, 'merged', ?, NULL, NULL, ?, ?)",
            (
                founding_agg_review_id,
                REPOSITORY,
                REPAIR_AGGREGATE_BRANCH,
                REPAIR_AGGREGATE_PR,
                _repair_sha("raggfoundercand"),
                REPAIR_ORIGIN_SHA,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "UPDATE aggregate_pull_requests SET founding_review_id = ? "
            "WHERE project_key = 'demo' AND pr_number = ?",
            (founding_agg_review_id, REPAIR_AGGREGATE_PR),
        )

    # Not yet bound at all: ``_ci_resolution`` proves nothing and NOTHING
    # converges.
    unbound = await acceptance.service.reconcile_stacked_candidates("demo")
    assert unbound == ()
    assert (
        acceptance.database.execute(
            "SELECT state FROM aggregate_stack_members WHERE "
            "project_key = 'demo' AND pr_number = ? AND candidate_sha = ?",
            (REPAIR_PR, REPAIR_MEMBER_CANDIDATE),
        ).fetchone()["state"]
        == "stacked"
    )
    assert (
        acceptance.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE "
            "project_key = 'demo'"
        ).fetchone()["state"]
        == "settling"
    )

    # Bound (ci-repair-merged's own write) but its OWN CI is still
    # unresolved: still nothing converges.
    with acceptance.database.transaction() as connection:
        acceptance.window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=REPAIR_SUCCESSOR_SHA,
            corrective=ProvenMerge(
                project_key="demo",
                repository=REPOSITORY,
                pr_number=REPAIR_PR,
                candidate_sha=REPAIR_HEAD,
                candidate_branch=REPAIR_BRANCH,
                merge_sha=merge_sha,
                integration_branch="main",
                relation="reviewed_tree_equivalent",
            ),
            custody_pr_number=REPAIR_PR,
            custody_head_sha=REPAIR_HEAD,
            custody_repository=REPOSITORY,
            custody_branch=REPAIR_BRANCH,
        )
    red = await acceptance.service.reconcile_stacked_candidates("demo")
    assert red == ()
    assert (
        acceptance.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE "
            "project_key = 'demo'"
        ).fetchone()["state"]
        == "settling"
    )

    # The corrective's own CI resolves: both the repair PR's member and
    # the original aggregate's member converge, and the ORIGINAL
    # aggregate closes.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE ci_merge_ledger SET state = 'resolved' WHERE "
            "project_key = 'demo' AND merge_sha = ?",
            (merge_sha,),
        )
    outcomes = await acceptance.service.reconcile_stacked_candidates("demo")
    outcome_review_ids = {outcome.review_id for outcome in outcomes}
    assert repair_member_record.review_id in outcome_review_ids
    assert agg_member_record.review_id in outcome_review_ids
    assert (
        acceptance.database.execute(
            "SELECT state FROM aggregate_stack_members WHERE "
            "project_key = 'demo' AND pr_number = ? AND candidate_sha = ?",
            (REPAIR_PR, REPAIR_MEMBER_CANDIDATE),
        ).fetchone()["state"]
        == "integrated"
    )
    assert (
        acceptance.database.execute(
            "SELECT state FROM aggregate_stack_members WHERE "
            "project_key = 'demo' AND pr_number = ? AND candidate_sha = ?",
            (REPAIR_AGGREGATE_PR, agg_member_candidate),
        ).fetchone()["state"]
        == "integrated"
    )
    assert (
        acceptance.database.execute(
            "SELECT state FROM aggregate_pull_requests WHERE "
            "project_key = 'demo'"
        ).fetchone()["state"]
        == "closed"
    )
    # Never the repair row's own state -- only ``consume_landed_in``
    # (ci-repair-merged, not exercised here) may transition it.
    assert (
        acceptance.database.execute(
            "SELECT state FROM ci_repair_custody WHERE project_key = "
            "'demo' AND pr_number = ?",
            (REPAIR_PR,),
        ).fetchone()["state"]
        == "finalizing"
    )


# -- (e) prove/consume admission under the repair binding -------------------


@pytest.mark.asyncio
async def test_a_repair_row_no_longer_live_is_not_a_custody_target(
    acceptance: Acceptance,
) -> None:
    """Scoped to what ``reviews.py`` owns (``merge.prove_stack_admission``/
    ``consume_admitted_binding`` are aggregate-only and called from
    ``merger_turns.py``, out of this file's claimed surface -- see the
    final report). Once a repair row is no longer LIVE (here,
    ``CiRepairCustody.abandon``), ``_live_custody_target`` stops
    resolving it at all: this is the exact building block a
    stale-revision admission refusal in ``merge.consume_admitted_binding``/
    ``CodexMerger.admit_wake`` would need, and it already works
    correctly for the fence."""

    custody, _founder = await _repair_target(acceptance)
    _repair_custody_service(acceptance).abandon(
        "demo",
        REPAIR_PR,
        expected_custody_revision=custody.custody_revision,
        expected_merger_thread_id="thr_stored",
        expected_merger_generation=1,
        reason="superseded by a fresh corrective",
        by="operator",
    )

    later_admitted = _admit_directly(
        acceptance,
        issue_id="ENG-3615-post-abandon",
        sha=REPAIR_HEAD,
        branch=REPAIR_BRANCH,
        event_id="evt-repair-post-abandon",
    )
    later_verdict = parse_verdict(
        json.dumps(
            {
                "verdict": "approved",
                "repository": REPOSITORY,
                "branch": REPAIR_BRANCH,
                "reviewed_sha": REPAIR_HEAD,
                "packets": [],
            }
        ),
        expected=VerdictBinding(
            repository=REPOSITORY, branch=REPAIR_BRANCH, reviewed_sha=REPAIR_HEAD
        ),
    ).with_pr_number(REPAIR_PR)
    record = await acceptance.service.record_verdict(
        later_admitted, "ENG-3615-post-abandon", later_verdict
    )

    # No live custody target names #3615 any more, so this is now an
    # ORDINARY exact-head review with NO fence at all -- never
    # AGGREGATE_ACCEPTING or AGGREGATE_NON_MEMBER.
    assert acceptance.service._aggregate_settlement_fence(record) is None
    row = acceptance.database.execute(
        "SELECT state FROM ci_repair_custody WHERE project_key = 'demo' "
        "AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["state"] == "abandoned"


@pytest.mark.asyncio
async def test_reconcile_external_merge_records_repair_landing_without_ledger_row(
    acceptance: Acceptance,
) -> None:
    """(Coordinator pre-submission critique, HIGH) ``reconcile_external_
    merge`` -- the ``merge-reconcile`` CLI's production entry for a pull
    request merged before verdict settlement -- must make the SAME
    ``is_repair_founder`` determination ``_drive_merge`` makes at both of
    its own ``_settle_proven`` call sites. Before this fix it always took
    the ordinary branch and inserted the corrective merge sha as a plain
    unresolved ``ci_merge_ledger`` row, after which
    ``CiWindow.bind_custody_repair_in`` refuses forever ("a merge cannot
    be used as a corrective twice") and the repair row is stuck
    ``finalizing`` with no ``landed_merge_sha``.

    Scoped to what this file owns: ``MergeFlow.record_ci_repair_merged``
    itself lives in ``merge_flow.py`` (not claimed here), so its custody
    path's success is proven at the exact primitive it calls --
    ``CiWindow.bind_custody_repair_in`` -- succeeding against the ledger
    this method left untouched, never pre-poisoned."""

    custody, _founder = await _repair_target(acceptance)
    _finalize_repair(acceptance, custody)
    merge_sha = merge_sha_for(REPAIR_HEAD)
    acceptance.git.ancestor[(merge_sha, "origin/main")] = True
    acceptance.git.ancestor[(REPAIR_HEAD, merge_sha)] = True
    acceptance.github.full_pulls[REPAIR_PR] = open_pull(
        number=REPAIR_PR,
        repository=REPOSITORY,
        head_ref=REPAIR_BRANCH,
        head_sha=REPAIR_HEAD,
        base_ref="main",
        state="closed",
        merged=True,
        mergeable=None,
        merge_commit_sha=merge_sha,
    )
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-repair-founder",
        status="FABLE_READY",
        candidate_sha=REPAIR_HEAD,
        base_sha=BASE,
        branch=REPAIR_BRANCH,
        linear_issues=("ENG-3615",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )

    outcome = await acceptance.service.reconcile_external_merge(
        project_key="demo",
        issue_id="ENG-3615",
        manifest=manifest,
        pr_number=REPAIR_PR,
    )

    assert outcome.state == "merged"
    assert acceptance.github.merge_calls == []
    row = acceptance.database.execute(
        "SELECT state, landed_merge_sha, landed_combined_head_sha, "
        "landed_relation FROM ci_repair_custody WHERE project_key = "
        "'demo' AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    # Never the repair row's own transition to settle/consume -- only
    # ``consume_landed_in`` (ci-repair-merged) may make that.
    assert row["state"] == "finalizing"
    assert row["landed_merge_sha"] == merge_sha
    assert row["landed_combined_head_sha"] == REPAIR_HEAD
    assert row["landed_relation"] is not None
    assert (
        acceptance.database.execute(
            "SELECT 1 FROM ci_merge_ledger WHERE project_key = 'demo' "
            "AND merge_sha = ?",
            (merge_sha,),
        ).fetchone()
        is None
    )

    # The existing ci-repair-merged custody path -- unpoisoned -- now
    # succeeds against exactly this landed row.
    with acceptance.database.transaction() as connection:
        acceptance.window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=REPAIR_SUCCESSOR_SHA,
            corrective=ProvenMerge(
                project_key="demo",
                repository=REPOSITORY,
                pr_number=REPAIR_PR,
                candidate_sha=REPAIR_HEAD,
                candidate_branch=REPAIR_BRANCH,
                merge_sha=merge_sha,
                integration_branch="main",
                relation=str(row["landed_relation"]),
            ),
            custody_pr_number=REPAIR_PR,
            custody_head_sha=REPAIR_HEAD,
            custody_repository=REPOSITORY,
            custody_branch=REPAIR_BRANCH,
        )
    ledger_after = acceptance.database.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (merge_sha,),
    ).fetchone()
    assert ledger_after["state"] == "unresolved"


@pytest.mark.asyncio
async def test_reconcile_external_merge_ordinary_candidate_unchanged(
    acceptance: Acceptance,
) -> None:
    """The non-custody path keeps its prior behavior byte-for-byte: no
    live custody/aggregate target names this pull request, so
    ``is_repair_founder`` is ``False`` and the ordinary merge sha IS
    recorded in ``ci_merge_ledger``, exactly as every pre-INFRA-364
    external reconciliation did."""

    acceptance.seed_provenance("ENG-9", GOOD)
    acceptance.git.ancestor[(merge_sha_for(GOOD), "origin/main")] = True
    acceptance.git.ancestor[(GOOD, merge_sha_for(GOOD))] = True
    acceptance.github.full_pulls[14] = open_pull(
        number=14,
        head_sha=GOOD,
        head_ref="feature/eng-9",
        state="closed",
        merged=True,
        mergeable=None,
        merge_commit_sha=merge_sha_for(GOOD),
    )
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-ordinary-external",
        status="FABLE_READY",
        candidate_sha=GOOD,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )

    outcome = await acceptance.service.reconcile_external_merge(
        project_key="demo",
        issue_id="ENG-9",
        manifest=manifest,
        pr_number=14,
    )

    assert outcome.state == "merged"
    ledger = acceptance.database.execute(
        "SELECT 1 FROM ci_merge_ledger WHERE project_key = 'demo' AND "
        "merge_sha = ?",
        (merge_sha_for(GOOD),),
    ).fetchone()
    assert ledger is not None


@pytest.mark.asyncio
async def test_the_normal_fable_rework_path_retires_the_pending_ci_correction(
    acceptance: Acceptance,
) -> None:
    """INFRA-375 pre-submission critique, finding C: after
    ``escalate_ci_failure_in`` returns a correction to the Fable lead
    (writer lease fable-held), the ORDINARY Fable rework path -- not a
    hand-crafted shortcut -- retires that EXACT correction and hands the
    lease back to Sol.

    The submission-boundary prover/reserver
    (``lead_outbox.prove_correction_binding`` /
    ``reserve_correction_binding_in`` -- exactly what ``merge_flow.
    build_merge_flow`` wires into ``CandidateEmitter``) seal and hold the
    parent binding; the emission boundary transfers the writer lease
    fable -> sol (``WorktreeLeases.transfer_writer``, the same call
    ``CandidateEmitter.emit`` composes through its ``lease_transfer``
    port); and ``CodexMerger.register_wake`` -- the SAME transaction
    production's submission boundary runs -- retires the correction via
    ``lead_outbox.retire_correction_in`` (``codex_merger.py``
    ``_retire_bound_correction``, ~3288-3394), re-proving the reservation
    and the sol-owned lease first."""

    outcome = await _merged_then_failed(acceptance)
    outbox = acceptance.ci_outbox

    with acceptance.database.transaction() as connection:
        record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="needs a redesign"
        )
    assert record.state == "qa_rejected"
    assert correction.source == "ci_failure"
    assert _lease_writer(acceptance) == "builder"
    pending = outbox.pending("demo")
    assert len(pending) == 1
    correction_id = pending[0].correction_id
    correction_state_before = acceptance.database.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()["state"]
    assert correction_state_before == "pending"

    branch = "feature/eng-9"
    rework_head = "9" * 40

    def _is_ancestor(commit: str, descendant: str) -> bool:
        return commit == GOOD and descendant == rework_head

    with acceptance.database.transaction() as connection:
        binding = prove_correction_binding(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            branch=branch,
            candidate_sha=rework_head,
            correction_id=correction_id,
            is_ancestor=_is_ancestor,
        )
    assert binding is not None and binding["correctionId"] == correction_id

    event_id = _next_event_id(acceptance)
    with acceptance.database.transaction() as connection:
        reservation = reserve_correction_binding_in(
            connection,
            acceptance.events,
            binding=binding,
            candidate_sha=rework_head,
            replacement_event_id=event_id,
            now=NOW,
        )
    assert reservation.epoch == 0
    assert reservation.replayed is False

    lease_id = str(
        acceptance.database.execute(
            "SELECT lease_id FROM worktree_leases WHERE issue_id = ?",
            ("ENG-9",),
        ).fetchone()["lease_id"]
    )
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    # The emission boundary's OWN hand-over: fable -> sol, exactly once,
    # right before the manifest is registered -- the same
    # ``WorktreeLeases.transfer_writer`` call ``CandidateEmitter.emit``
    # composes through its ``lease_transfer`` port.
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thread-sol:1",
        observed_head=rework_head,
        tree_clean=True,
        submitted_candidate_sha=rework_head,
    )
    assert _lease_writer(acceptance) == "reviewer"

    def _lease_transfer_count() -> int:
        return int(
            acceptance.database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'worktree.writer_transferred' AND aggregate_id = ?",
                (lease_id,),
            )
        )

    def _resolved_count() -> int:
        return int(
            acceptance.database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'lead_correction.resolved' AND aggregate_id = ?",
                (correction_id,),
            )
        )

    # Baseline: this includes escalation's own sol -> fable return plus
    # the fable -> sol hand-over just made above. The point under test
    # is that registering the wake below does not add a THIRD.
    lease_transfers = _lease_transfer_count()

    manifest_root = acceptance.root / "wake-manifests"
    manifest_root.mkdir(parents=True, exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=reservation.replacement_event_id,
        status="FABLE_READY",
        candidate_sha=rework_head,
        base_sha=BASE,
        branch=branch,
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
        correction_binding=binding,
    )
    path = write_manifest(manifest_root, manifest, head_sha=rework_head)
    snapshot = read_manifest_snapshot(path, root=manifest_root)
    event = wake_event_for(manifest, path, reservation_event_id=reservation.event_id)

    settlement_effects_before = int(
        acceptance.database.scalar("SELECT COUNT(*) FROM external_effects")
    )

    registration = acceptance.merger.register_wake("demo", event, manifest=snapshot)
    assert registration.state != "conflict"

    resolved_row = acceptance.database.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    assert resolved_row["state"] == "resolved"
    assert _resolved_count() == 1
    assert _lease_writer(acceptance) == "reviewer"

    # Replaying the SAME registration (a redelivered wake, or a crash
    # retry after this transaction already committed) is a no-op: the
    # correction stays resolved by this exact replacement, the lease
    # transfer never runs a second time, and no duplicate projection or
    # settlement effect appears.
    registration_again = acceptance.merger.register_wake(
        "demo", event, manifest=snapshot
    )
    assert registration_again.state != "conflict"
    assert _resolved_count() == 1
    assert _lease_transfer_count() == lease_transfers
    assert (
        int(acceptance.database.scalar("SELECT COUNT(*) FROM external_effects"))
        == settlement_effects_before
    )


# --- INFRA-393 S4 / INFRA-524 (INFRA-400 slice 3, state B): correction -----
# --- source label no longer varies with the project's merger runtime -------


def test_correction_source_always_mints_the_role_named_spelling() -> None:
    """``ReviewService._correction_source`` (INFRA-524, state B): every
    FRESH correction now mints :data:`hermes_orchestrator.reviews.
    REVIEW_SOURCE` (``"review"``) -- with a ``merger_runtime`` resolver
    wired (whichever runtime it resolves to, codex or claude-code) or
    with none wired at all (every existing ``ReviewService``
    construction site before this slice, and every test double that
    never passes it).

    Before this slice (INFRA-393 S4 through INFRA-517, state A),
    ``_correction_source`` returned ``codex_review`` for a project
    resolving to codex and ``claude_review`` for one resolving to
    claude-code -- the two legacy literals this codebase has ever
    written, read fresh per project from ``_merger_runtime``. State B
    stops consulting ``_merger_runtime`` for the label entirely; which
    runtime reviewed is no longer part of the correction's identity."""

    service = ReviewService.__new__(ReviewService)
    service._merger_runtime = None
    assert (
        service._correction_source("demo") == hermes_orchestrator.reviews.REVIEW_SOURCE
    )

    service._merger_runtime = lambda project_key: (
        "claude-code" if project_key == "claude-proj" else "codex"
    )
    for project_key in ("demo", "claude-proj"):
        assert (
            service._correction_source(project_key)
            == hermes_orchestrator.reviews.REVIEW_SOURCE
        )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("codex_review", "review"),
        ("claude_review", "review"),
        ("review", "review"),
    ],
)
def test_canonical_review_source_normalizes_every_accepted_spelling(
    source: str, expected: str
) -> None:
    """:func:`hermes_orchestrator.reviews.canonical_review_source` maps
    every spelling a ``lead_corrections`` review correction has ever
    been written under -- both legacy merger-runtime labels this
    codebase has ever written, and the role-named spelling this slice
    (state B) mints -- to the one canonical value, so a reader never has
    to enumerate :data:`REVIEW_CORRECTION_SOURCES` itself."""

    assert hermes_orchestrator.reviews.canonical_review_source(source) == expected


@pytest.mark.parametrize(
    "source",
    [
        "ci_failure",
        "qa_rejection",
        "graph_same_scope",
        # INFRA-517: the two hand-written operator clarification labels
        # (live db, section 1.4 of docs/infra-400-diagnosis.md) -- no
        # code writes or reads these, and this rename must not start
        # misclassifying them as reviewer corrections.
        "codex_review_clarification",
        "codex_review_clarification_followup",
    ],
)
def test_canonical_review_source_passes_through_every_non_reviewer_source(
    source: str,
) -> None:
    """A correction ``source`` that is not a reviewer label -- a
    different correction kind, or one of the two hand-written operator
    clarification labels that no code writes or reads -- passes through
    :func:`canonical_review_source` unchanged, so those labels keep
    working exactly as before this slice."""

    assert hermes_orchestrator.reviews.canonical_review_source(source) == source


# --- INFRA-393 critique M6 / INFRA-524 (INFRA-400 slice 3, state B): a -----
# --- corrections_required replay against a row minted under a LEGACY ------
# --- spelling still dedups onto it -- existing rows are never rewritten ---


def _whole_rows(acceptance: Acceptance, table: str) -> list[tuple[Any, ...]]:
    return [
        tuple(row)
        for row in acceptance.database.execute(
            f"SELECT * FROM {table} ORDER BY rowid"
        ).fetchall()
    ]


def _corrections_required_verdict(branch: str, pr_number: int) -> Any:
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=GOOD)
    document: dict[str, Any] = {
        "verdict": "corrections_required",
        "repository": REPOSITORY,
        "branch": branch,
        "reviewed_sha": GOOD,
        "packets": [
            {
                "severity": "Critical",
                "repository": REPOSITORY,
                "branch": branch,
                "reviewed_sha": GOOD,
                "evidence": "merge proof accepts an unrelated tree",
                "acceptance_criterion": "proof binds the reviewed tree",
                "required_correction": "compare trees before proving",
                "required_tests": ["test_unrelated_tree_is_rejected"],
            }
        ],
    }
    return parse_verdict(json.dumps(document), expected=binding).with_pr_number(
        pr_number
    )


@pytest.mark.parametrize("recorded_source", ["codex_review", "claude_review"])
@pytest.mark.asyncio
async def test_complete_review_dedups_onto_a_row_minted_under_a_legacy_spelling(
    acceptance: Acceptance,
    recorded_source: str,
) -> None:
    """Before this slice (state A, INFRA-517, and every binary before
    it), a ``lead_corrections`` review correction was minted under one
    of the two legacy runtime spellings -- standing in for that here via
    a one-call patch of ``_correction_source``, since this candidate's
    shipped code no longer ever returns one. INFRA-524 never rewrites
    existing rows, so replayed under this candidate's REAL, unmodified
    code (``_correction_source`` mints only :data:`hermes_orchestrator.
    reviews.REVIEW_SOURCE`), the SAME candidate's correction must still
    dedup onto the existing legacy row via ``_find_review_correction_in``
    / ``_deliver_review_correction_in`` (unchanged since INFRA-393
    critique M6 and again since state A) instead of inserting a second
    row under the new spelling."""

    outbox = _wire_real_lead_outbox(acceptance)
    notified: list[str] = []
    outbox.subscribe(lambda correction: notified.append(correction.correction_id))

    event, branch, pr_number = acceptance.prepare("ENG-9", GOOD, pr_number=14)
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    verdict = _corrections_required_verdict(branch, pr_number)

    # Stand in for a pre-INFRA-524 binary: patch the mint to a legacy
    # spelling for exactly this first call.
    acceptance.service._correction_source = lambda _project_key: recorded_source

    first = await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert first.state == "corrections_required"
    [recorded] = outbox.pending("demo")
    assert recorded.source == recorded_source
    corrections_before = _whole_rows(acceptance, "lead_corrections")
    queued_before = len(_events_of(acceptance, "lead_correction.queued"))
    assert queued_before == 1

    # Restore this candidate's REAL shipped code: state B always mints
    # "review", never the legacy spelling the existing row carries.
    del acceptance.service._correction_source
    assert (
        acceptance.service._correction_source("demo")
        == hermes_orchestrator.reviews.REVIEW_SOURCE
        != recorded_source
    )

    replayed = await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert replayed.state == "corrections_required"
    assert replayed.review_id == first.review_id
    # Whole-table comparison: not one column of the single existing row
    # changed, and no second row exists under either label.
    assert _whole_rows(acceptance, "lead_corrections") == corrections_before
    assert len(corrections_before) == 1
    assert len(_events_of(acceptance, "lead_correction.queued")) == queued_before
    # The replay re-signals the SAME correction (the documented crash
    # recovery for a lost notification) and never a second one.
    assert set(notified) == {recorded.correction_id}
    assert [item.correction_id for item in outbox.pending("demo")] == [
        recorded.correction_id
    ]


@pytest.mark.asyncio
async def test_complete_review_mints_the_role_named_source_for_a_fresh_correction(
    acceptance: Acceptance,
) -> None:
    """The normal-success case for this slice: with NO patch of
    ``_correction_source``, ``complete_review`` (the entry point every
    settlement path composes) mints a fresh ``lead_corrections`` row --
    and the outbox correction it notifies -- under the role-named
    spelling, not either legacy runtime literal."""

    outbox = _wire_real_lead_outbox(acceptance)
    event, branch, pr_number = acceptance.prepare("ENG-9", GOOD, pr_number=14)
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    verdict = _corrections_required_verdict(branch, pr_number)

    minted = await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert minted.state == "corrections_required"
    [recorded] = outbox.pending("demo")
    assert recorded.source == hermes_orchestrator.reviews.REVIEW_SOURCE
    assert (
        acceptance.database.scalar("SELECT source FROM lead_corrections")
        == hermes_orchestrator.reviews.REVIEW_SOURCE
    )


# --- INFRA-524 (INFRA-400 slice 3, state B): B->A rollback safety ----------


@pytest.mark.asyncio
async def test_state_a_readers_dedup_a_row_state_b_wrote(
    acceptance: Acceptance,
) -> None:
    """Proves the direction docs/infra-400-diagnosis.md's slice plan
    calls out as safe: rolling state B's WRITES back to state A after
    rows already carry the role-named spelling.

    This slice's diff touches only ``_correction_source``'s body and
    its surrounding comments -- ``_find_review_correction_in`` and
    ``_deliver_review_correction_in`` (the readers that matter for
    dedup) and :data:`REVIEW_CORRECTION_SOURCES` /
    :func:`canonical_review_source` are byte-identical to what state A
    (INFRA-517, merged) shipped. So the state-A reader IS the current
    reader: two real, unpatched ``complete_review`` calls for the SAME
    candidate -- the first mints a fresh ``"review"`` row, the second
    replays the identical verdict -- exercise exactly the reader code a
    rolled-back state-A binary would run, and it must find and dedup
    onto the existing row rather than insert a second one.

    The other direction -- a row minted under a LEGACY spelling (an
    actual pre-state-A binary, or a rollback of THIS slice's writes) --
    is exercised by
    ``test_complete_review_dedups_onto_a_row_minted_under_a_legacy_spelling``:
    this candidate's unmodified reader code finds that row too, because
    the dedup loop over :data:`REVIEW_CORRECTION_SOURCES` hasn't changed
    since state A introduced it.
    """

    outbox = _wire_real_lead_outbox(acceptance)
    notified: list[str] = []
    outbox.subscribe(lambda correction: notified.append(correction.correction_id))

    event, branch, pr_number = acceptance.prepare("ENG-9", GOOD, pr_number=14)
    admitted = acceptance.admission.admit("demo", event, received_generation=1)
    verdict = _corrections_required_verdict(branch, pr_number)

    minted = await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert minted.state == "corrections_required"
    [recorded] = outbox.pending("demo")
    assert recorded.source == hermes_orchestrator.reviews.REVIEW_SOURCE
    corrections_before = _whole_rows(acceptance, "lead_corrections")
    queued_before = len(_events_of(acceptance, "lead_correction.queued"))
    assert queued_before == 1

    replayed = await acceptance.service.complete_review(admitted, "ENG-9", verdict)

    assert replayed.state == "corrections_required"
    assert replayed.review_id == minted.review_id
    # Whole-table comparison: the replay wrote nothing new -- it found
    # the "review"-labeled row and reused it.
    assert _whole_rows(acceptance, "lead_corrections") == corrections_before
    assert len(corrections_before) == 1
    assert len(_events_of(acceptance, "lead_correction.queued")) == queued_before
    assert set(notified) == {recorded.correction_id}
    assert [item.correction_id for item in outbox.pending("demo")] == [
        recorded.correction_id
    ]


# ---------------------------------------------------------------------------
# INFRA-313 (slice B): a corrections_required verdict plans a rework packet
# ---------------------------------------------------------------------------


def _register_real_lane(acceptance: Acceptance, *, issue_id: str) -> str:
    """A live lease for ``issue_id`` at a REAL directory under the harness
    root -- ``SubagentPackets.create`` (the ledger the delivery plans the
    rework packet through) refuses a lane that does not exist on disk."""

    lane = acceptance.root / f"lane-{issue_id.lower()}"
    lane.mkdir(exist_ok=True)
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path="/repo/demo",
            path=str(lane),
            branch=f"feature/{issue_id.lower()}",
            remote="origin",
        )
    )
    return str(lane)


def _rework_row(acceptance: Acceptance, correction_id: str) -> Any:
    return acceptance.database.execute(
        "SELECT * FROM subagent_packets WHERE packet_id = ?",
        (f"rework:{correction_id}",),
    ).fetchone()


@pytest.mark.asyncio
async def test_a_corrections_required_verdict_plans_a_graph_visible_rework_packet(
    acceptance: Acceptance,
) -> None:
    """INFRA-313 (slice B), through the production entry point: a
    ``corrections_required`` verdict recorded by
    ``ReviewService.complete_review`` delivers the correction through
    ``LeadCorrectionOutbox.deliver_in`` inside the verdict's own
    settlement transaction -- and that SAME transaction now plans the
    correction's rework packet (``rework:<correction_id>``, planned,
    bound to the seat's development cell and the issue lane). The
    return itself (``return_corrections_to_lead`` -> ``in_development``)
    is unchanged; the graph then derives the packet as parked work
    under the running issue, ``select_dispatch`` reads it from the same
    snapshot, and ``work-context`` lists it under the pending
    correction with its parked reason as the wait reason."""

    from hermes_orchestrator.scheduler import graph_snapshot

    acceptance.seat_cell(session_id=SESSION)
    lane = _register_real_lane(acceptance, issue_id="ENG-9")
    outbox = _wire_real_lead_outbox(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    assert outcome.state == "corrections_required"
    [correction] = outbox.pending("demo")
    row = _rework_row(acceptance, correction.correction_id)
    assert row is not None
    assert row["state"] == "planned"
    assert row["issue_id"] == "ENG-9"
    assert row["cell_id"] == "cell-demo"
    assert row["session_id"] == SESSION
    assert row["worktree"] == lane
    assert json.loads(row["allowed_files_json"]) == ["test_unrelated_tree_is_rejected"]
    assert row["resource_note"].startswith(
        f"correction_rework: correction {correction.correction_id} "
        f"({hermes_orchestrator.reviews.REVIEW_SOURCE}) reviewed {THIRD}"
    )
    # Journaled in the verdict's settlement transaction, beside the
    # review's own ``review.corrections`` and ``lead_correction.queued``.
    sequences = acceptance.database.execute(
        "SELECT event_type, sequence FROM events WHERE event_type IN "
        "('review.corrections', 'lead_correction.queued', "
        "'subagent_packet.planned', 'lead_correction.rework_planned') "
        "ORDER BY sequence"
    ).fetchall()
    assert [r["event_type"] for r in sequences] == [
        "review.corrections",
        "subagent_packet.planned",
        "lead_correction.rework_planned",
        "lead_correction.queued",
    ]
    queued = acceptance.database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.queued' AND correlation_id = ?",
        (correction.correction_id,),
    ).fetchone()
    assert json.loads(queued["payload_json"])["rework_packet"] == {
        "packet_id": f"rework:{correction.correction_id}",
        "state": "planned",
        "planned": True,
        "replayed": False,
        "refusal": None,
        "detail": None,
    }

    # The return itself is exactly as before: the issue is back in
    # development once the post-commit return has run.
    await acceptance.service.reconcile_pending_returns("demo")
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT

    graph, selection = graph_snapshot(
        acceptance.database, "demo", now=NOW, slot_limit=6
    )
    node_id = f"packet:rework:{correction.correction_id}"
    node = next(n for n in graph.nodes if n.node_id == node_id)
    assert node.kind == "packet" and node.issue_id == "ENG-9"
    assert node.state == "ready"
    # INFRA-313 slice C: the lane rework packet is the parent's own
    # CONTINUATION -- with a free slot it is eligible and selected (see
    # tests/test_project_work_graph.py::TestReworkContinuation).
    assert node.dispatch_eligible is True
    assert node.parked_reason is None
    assert node_id in graph.eligible
    assert node_id in selection.selected

    context = work_context(acceptance.database, SESSION, slot_limits=lambda _p: 6)
    assert context is not None
    [entry] = context["pending_corrections"]
    assert entry["correction_id"] == correction.correction_id
    assert entry["rework_packet"]["packet_id"] == f"rework:{correction.correction_id}"
    assert entry["rework_packet"]["parked_reason"] is None
    assert entry["rework_packet"]["selected"] is True
    # An eligible rework packet is the lead's own to launch: the
    # pre-313 ``wait_reason=None`` stands.
    assert context["wait_reason"] is None

    # Replay: the reconstruction path ``record_verdict_in`` takes for a
    # pre-fix row (``deliver_in`` on the settlement connection, same
    # candidate) converges on the SAME correction and the SAME packet --
    # zero new rows, zero new events.
    packets_before = acceptance.database.scalar("SELECT COUNT(*) FROM subagent_packets")
    events_before = _event_count(acceptance)
    with acceptance.database.transaction() as connection:
        replayed = outbox.deliver_in(
            connection,
            "ENG-9",
            correction.packets,
            source=hermes_orchestrator.reviews.REVIEW_SOURCE,
        )
    assert replayed.correction_id == correction.correction_id
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM subagent_packets")
        == packets_before
    )
    assert _event_count(acceptance) == events_before


@pytest.mark.asyncio
async def test_a_corrections_required_verdict_without_a_lane_still_delivers(
    acceptance: Acceptance,
) -> None:
    """No live lease for the issue: the verdict, its correction and its
    return are byte-for-byte what they were before INFRA-313 -- the
    rework packet is refused typed (``rework_lane_missing``) on the
    queued event, with zero packet writes."""

    acceptance.seat_cell(session_id=SESSION)
    outbox = _wire_real_lead_outbox(acceptance)

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    assert outcome.state == "corrections_required"
    [correction] = outbox.pending("demo")
    assert _rework_row(acceptance, correction.correction_id) is None
    assert acceptance.database.scalar("SELECT COUNT(*) FROM subagent_packets") == 0
    queued = acceptance.database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.queued' AND correlation_id = ?",
        (correction.correction_id,),
    ).fetchone()
    assert json.loads(queued["payload_json"])["rework_packet"]["refusal"] == (
        "rework_lane_missing"
    )
    await acceptance.service.reconcile_pending_returns("demo")
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    context = work_context(acceptance.database, SESSION, slot_limits=lambda _p: 6)
    assert context is not None
    assert context["pending_corrections"] == [
        {
            "correction_id": correction.correction_id,
            "issue_id": "ENG-9",
            "rework_packet": None,
            "rework_refusal": "rework_lane_missing",
        }
    ]
    assert context["wait_reason"] is None


# --- INFRA-443: the publication slot is freed during rework --------------
#
# The operator's standing rule -- a pull request whose candidate is in
# ``corrections_required`` holds the one publication slot and must be
# closed while the rework runs -- was applied BY HAND four times on
# September 21 (#331..#334), each time after the whole queue had already
# stalled. These drive the automatic close through the same production
# entry points the rest of this file uses: ``complete_review`` (the
# verdict itself) and ``resume_settlements`` (what ``hermes merge-settle
# --project demo`` runs).


def _pr_close_marker(acceptance: Acceptance, review_id: str) -> Any:
    row = acceptance.database.execute(
        "SELECT payload_json FROM events WHERE event_id = ?",
        (f"event:review.pr_closed:{review_id}",),
    ).fetchone()
    return None if row is None else json.loads(row["payload_json"])


def _pr_close_deferrals(acceptance: Acceptance, review_id: str) -> list[Any]:
    rows = acceptance.database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'review.pr_close_deferred' AND aggregate_id = ? ORDER BY sequence",
        (review_id,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


@pytest.mark.asyncio
async def test_a_corrections_verdict_closes_the_candidate_pull_request(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 acceptance 1 and 5: a ``corrections_required`` verdict on
    a candidate with an open, non-custody pull request closes that pull
    request, with an explanatory comment, without human action -- and the
    single publication slot the next candidate needs is free immediately
    afterwards."""

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    assert outcome.state == "corrections_required"
    assert acceptance.github.close_calls == [
        (
            REPOSITORY,
            14,
            hermes_orchestrator.reviews.CORRECTIONS_CLOSE_COMMENT,
        )
    ]
    assert acceptance.github.full_pulls[14].state == "closed"
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker is not None
    assert marker["outcome"] == "closed"
    assert marker["repository"] == REPOSITORY
    assert marker["pr_number"] == 14
    assert marker["detail"] is None

    comment = acceptance.github.close_calls[0][2]
    assert "needs corrections" in comment
    assert "closed this pull request" in comment
    assert "publishes a fresh pull request for it automatically" in comment
    # No secret, no token, and no internal identifier that is not already
    # public on the pull request itself.
    for private in (outcome.review_id, "ENG-9", THIRD):
        assert private not in comment

    # Acceptance 5: the slot the single-open-PR rule counts is free, so
    # the next pending candidate publishes on the next pass.
    assert acceptance.github.list_open_pulls(REPOSITORY, base="main") == ()


@pytest.mark.asyncio
async def test_the_close_resolves_the_number_from_the_published_pull_request(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (BLOCKER): the number is resolved from the
    INFRA-381 publication row, because the review row carries NONE.

    ``MergerTurnService`` runs GitHub discovery only for an ``approved``
    verdict, so every ``corrections_required`` review is stamped
    ``with_pr_number(0)`` -- EVERY live row and every ``superseded`` one,
    re-verified read-only at 2026-09-22T03:18:52Z, including INFRA-385
    (#331), INFRA-395 (#332) and INFRA-399 (#333), each of which had an
    open published pull request at the reviewed head while its review row
    said 0. Acting on ``reviews.pr_number`` closes nothing in
    production. The proportion, not a count (round 3 DOC-UNTRUE d3-1):
    the row total grows with every corrections verdict, and what holds
    is that it is ALL of them."""

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    # The production shape, asserted rather than assumed.
    row = acceptance.database.execute(
        "SELECT pr_number FROM reviews WHERE review_id = ?", (outcome.review_id,)
    ).fetchone()
    assert row["pr_number"] == 0
    published = acceptance.database.execute(
        "SELECT pr_number, state FROM candidate_pull_requests "
        "WHERE head_ref = 'feature/eng-9' AND head_sha = ?",
        (THIRD,),
    ).fetchone()
    assert (published["state"], published["pr_number"]) == ("published", 14)

    # ...and the close still acted on the real pull request.
    assert acceptance.github.close_calls == [
        (REPOSITORY, 14, hermes_orchestrator.reviews.CORRECTIONS_CLOSE_COMMENT)
    ]
    assert acceptance.github.full_pulls[14].state == "closed"
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert (marker["outcome"], marker["pr_number"]) == ("closed", 14)


@pytest.mark.asyncio
async def test_a_pull_request_opened_outside_the_journal_is_never_closed(
    acceptance: Acceptance,
) -> None:
    """INFRA-532 (was INFRA-469's "closed by the verdict"): no
    ``published`` publication row names a pull request
    for this reviewed head, but GitHub HAS one open there (#14): opened
    by hand, or before the INFRA-381 journal existed.

    INFRA-469 correction (INFRA-212): the settlement's own inline close
    makes NO GitHub call for the no-number case -- it must work from a
    credential-free workspace -- and writes nothing, so the close stays
    owed (``discovery_owed``), never sealed ``no_pull_request``. The next
    recovery pass asks GitHub (``discover_pull_request``) -- and, since
    no Harness record names #14, leaves it open as ``not_ours`` even
    though its author is the operator's login: the operator's
    own pull requests share that login, so the author proves nothing."""

    from hermes_orchestrator.github import DiscoveredPull

    # INFRA-469 correction: discovery alone proves where #14 is, not who
    # opened it, so the fake answers with an author -- the operator's
    # account -- as GitHub's own list entry would.
    acceptance.github.discover_override = lambda repository, branch, head_sha: (
        DiscoveredPull(
            number=14,
            state="open",
            merged=False,
            head_sha=head_sha,
            merge_sha=None,
            repository=repository,
            head_repository=repository,
            base_ref="main",
            author=OPERATOR_LOGIN,
            title="ENG-9: hand-opened rework",
        )
    )
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True, publish=False)

    assert outcome.state == "corrections_required"
    # Settlement: zero GitHub calls, nothing sealed, the close still owed.
    assert acceptance.github.discover_calls == []
    assert acceptance.github.close_calls == []
    assert _pr_close_marker(acceptance, outcome.review_id) is None
    assert _pr_close_deferrals(acceptance, outcome.review_id) == []

    # The recovery pass discovers it and closes NOTHING.
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1
    assert acceptance.github.discover_calls == [(REPOSITORY, "feature/eng-9", THIRD)]
    assert acceptance.github.close_calls == []
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert (marker["outcome"], marker["pr_number"]) == ("not_ours", 14)
    assert marker["author"] == OPERATOR_LOGIN
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0


@pytest.mark.asyncio
async def test_own_pull_request_authors_confers_no_ownership_on_close(
    acceptance: Acceptance,
) -> None:
    """INFRA-532 correction eca56ce7: ``ProjectConfig.own_pull_request_authors``
    is kept on the config (existing ``config/projects.yaml`` files still
    set it), accepted, and completely ignored -- it confers no ownership.
    Same fixture as ``test_a_pull_request_opened_outside_the_journal_is_
    never_closed`` (a pull request discovered at the reviewed head, named
    by no ``candidate_pull_requests``/``aggregate_pull_requests``/
    ``ci_repair_custody`` row), except the project's config now names the
    discovered author explicitly. ``_discovered_pull_request_refusal``
    still refuses it, byte-for-byte, both called directly and through the
    production recovery pass."""

    from hermes_orchestrator.github import DiscoveredPull
    from hermes_orchestrator.reviews import _row_to_record

    project = acceptance.service._projects["demo"]
    acceptance.service._projects["demo"] = project.model_copy(
        update={"own_pull_request_authors": (OPERATOR_LOGIN,)}
    )
    assert acceptance.service._projects["demo"].own_pull_request_authors == (
        OPERATOR_LOGIN,
    )

    acceptance.github.discover_override = lambda repository, branch, head_sha: (
        DiscoveredPull(
            number=14,
            state="open",
            merged=False,
            head_sha=head_sha,
            merge_sha=None,
            repository=repository,
            head_repository=repository,
            base_ref="main",
            author=OPERATOR_LOGIN,
            title="ENG-9: hand-opened rework",
        )
    )
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True, publish=False)

    # Called directly: the configured author confers nothing.
    row = acceptance.database.execute(
        "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
    ).fetchone()
    record = _row_to_record(row)
    found = DiscoveredPull(
        number=14,
        state="open",
        merged=False,
        head_sha=THIRD,
        merge_sha=None,
        repository=REPOSITORY,
        head_repository=REPOSITORY,
        base_ref="main",
        author=OPERATOR_LOGIN,
        title="ENG-9: hand-opened rework",
    )
    refusal = acceptance.service._discovered_pull_request_refusal(record, found)
    assert refusal is not None
    assert f"opened by {OPERATOR_LOGIN}" in refusal
    assert "was NOT closed" in refusal

    # ...and through the production recovery pass: still not_ours, still
    # zero GitHub writes.
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1
    assert acceptance.github.close_calls == []
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert (marker["outcome"], marker["pr_number"]) == ("not_ours", 14)
    assert marker["author"] == OPERATOR_LOGIN


class _PullsOverHttp:
    """GitHub at the HTTP boundary for the four calls a corrections close
    makes: the ``head=owner:branch&state=all`` list, the full pull read,
    the comment POST and the close PATCH. Stateful, recording, and
    raising on any other request, so the exact wire traffic is asserted
    through the REAL ``GitHubClient``."""

    def __init__(
        self,
        pulls: dict[int, dict[str, Any]],
        *,
        list_status: int = 200,
        missing: frozenset[int] = frozenset(),
    ) -> None:
        self.pulls = pulls
        self.list_status = list_status
        # Pull numbers the LIST still returns but whose single read 404s
        # (a stale or inconsistent GitHub answer).
        self.missing = missing
        self.calls: list[tuple[str, str, Any]] = []

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> Any:
        from hermes_orchestrator.github import GitHubResponse

        self.calls.append((method, path, dict(query) if query else None))
        prefix = f"/repos/{REPOSITORY}/pulls"
        if method == "GET" and path == prefix:
            if self.list_status != 200:
                return GitHubResponse(self.list_status, {"message": "boom"})
            owner, branch = query["head"].split(":", 1)
            assert owner == REPOSITORY.split("/", 1)[0]
            assert query["state"] == "all"
            return GitHubResponse(
                200,
                [
                    pull
                    for pull in self.pulls.values()
                    if pull["head"]["ref"] == branch
                ],
            )
        if path.startswith(prefix + "/"):
            number = int(path.rsplit("/", 1)[1])
            if method == "GET" and number in self.missing:
                return GitHubResponse(404, {"message": "Not Found"})
            if method == "GET":
                return GitHubResponse(200, dict(self.pulls[number]))
            if method == "PATCH":
                self.pulls[number]["state"] = body["state"]
                return GitHubResponse(200, dict(self.pulls[number]))
        if method == "POST" and path.startswith(f"/repos/{REPOSITORY}/issues/"):
            return GitHubResponse(201, {"id": 1})
        raise AssertionError(f"unexpected GitHub call {method} {path}")


#: The operator's GitHub account in these fixtures (the owner of
#: ``REPOSITORY``) -- also the Harness publishing login, which is why an
#: author proves nothing about who opened a pull request (INFRA-532).
OPERATOR_LOGIN = "j-paterson"


def _http_pull(
    number: int,
    *,
    head_ref: str,
    head_sha: str,
    state: str,
    author: str,
    title: str,
    user_id: int = 1001,
) -> dict[str, Any]:
    """One GitHub pull-request payload in the REST shape (pulls list and
    single read), with its own distinct ``id``, ``node_id``, ``title``
    and ``user``."""

    return {
        "id": 900_000_000 + number,
        "node_id": f"PR_kwDO{number:08d}",
        "url": f"https://api.github.com/repos/{REPOSITORY}/pulls/{number}",
        "html_url": f"https://github.com/{REPOSITORY}/pull/{number}",
        "number": number,
        "title": title,
        "user": {
            "login": author,
            "id": user_id,
            "node_id": f"U_kgDO{user_id:08d}",
            "type": "User",
        },
        "state": state,
        "draft": False,
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": None,
        "head": {
            "sha": head_sha,
            "ref": head_ref,
            "repo": {"full_name": REPOSITORY},
        },
        "base": {"ref": "main", "repo": {"full_name": REPOSITORY}},
    }


async def _a_pre_journal_review_over_http(
    acceptance: Acceptance, http: _PullsOverHttp
) -> str:
    """The live INFRA-382 / #305 shape: a ``corrections_required`` review
    recorded before its pull request reached the INFRA-381 journal, owing
    its close (``review.return_pending``, no ``review.pr_closed``), while
    the journal holds ``published`` rows for the SAME branch at OTHER
    heads (#389, #393 in production). The service then talks to GitHub
    through the real ``GitHubClient`` over ``http``."""

    from hermes_orchestrator.github import GitHubClient

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True, publish=False)
    acceptance.publish("ENG-9", FOURTH, pr_number=389)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_id = ?",
            (f"event:review.pr_closed:{outcome.review_id}",),
        )
    acceptance.service._github = GitHubClient(
        transport=http, journal=acceptance.guarded_github.journal
    )
    return str(outcome.review_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("live_state", "expected", "expected_calls"),
    [
        ("open", "not_ours", [("GET", f"/repos/{REPOSITORY}/pulls")]),
        (
            "closed",
            "not_ours",
            [
                ("GET", f"/repos/{REPOSITORY}/pulls"),
                ("GET", f"/repos/{REPOSITORY}/pulls/305"),
            ],
        ),
    ],
)
async def test_a_pull_request_the_journal_never_saw_is_found_on_github(
    acceptance: Acceptance, live_state: str, expected: str, expected_calls: Any
) -> None:
    """INFRA-469 acceptance 1 and 3, narrowed by INFRA-532: the sweep
    finds the pull request at the reviewed sha on GitHub on the first
    pass and never writes ``no_pull_request`` for a head GitHub has a
    pull request at -- but no Harness record names #305, so even under
    the operator's own login it is ``not_ours``: zero writes, left as
    GitHub has it."""

    http = _PullsOverHttp(
        {
            305: _http_pull(
                305,
                head_ref="feature/eng-9",
                head_sha=THIRD,
                state=live_state,
                author=OPERATOR_LOGIN,
                title="INFRA-382: rework the reviewer wake",
            )
        }
    )
    review_id = await _a_pre_journal_review_over_http(acceptance, http)

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1

    assert [(method, path) for method, path, _query in http.calls] == expected_calls
    assert http.calls[0][2] == {
        "state": "all",
        "head": "j-paterson:feature/eng-9",
        "per_page": "100",
    }
    marker = _pr_close_marker(acceptance, review_id)
    assert (marker["outcome"], marker["pr_number"]) == (expected, 305)
    assert http.pulls[305]["state"] == live_state
    # Settled: the next pass makes no call and writes nothing.
    http.calls.clear()
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert http.calls == []


@pytest.mark.asyncio
async def test_a_head_with_no_pull_request_anywhere_settles_after_one_read(
    acceptance: Acceptance,
) -> None:
    """INFRA-469 acceptance 2: GitHub has no pull request at the reviewed
    head (only one at another head of the same branch), so the review
    still settles ``no_pull_request`` -- after exactly ONE GitHub read,
    and terminally."""

    http = _PullsOverHttp(
        {
            393: _http_pull(
                393,
                head_ref="feature/eng-9",
                head_sha=FOURTH,
                state="open",
                author=OPERATOR_LOGIN,
                title="ENG-9: candidate 444ddddddddd",
            )
        }
    )
    review_id = await _a_pre_journal_review_over_http(acceptance, http)

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1

    assert [(method, path) for method, path, _query in http.calls] == [
        ("GET", f"/repos/{REPOSITORY}/pulls")
    ]
    marker = _pr_close_marker(acceptance, review_id)
    assert (marker["outcome"], marker["pr_number"]) == ("no_pull_request", 0)
    assert "GitHub has no pull request" in marker["detail"]
    assert http.pulls[393]["state"] == "open"
    http.calls.clear()
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert http.calls == []


@pytest.mark.asyncio
async def test_a_failed_pull_request_lookup_defers_instead_of_settling(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-469: when GitHub cannot ANSWER whether a pull request exists
    at the reviewed head, nothing terminal is written. The close defers
    under the existing budget with the existing clearing command, and the
    next pass -- GitHub reachable again -- finds the pull request (and,
    INFRA-532, leaves it open: no Harness record names it)."""

    from hermes_orchestrator.command_names import render

    http = _PullsOverHttp(
        {
            305: _http_pull(
                305,
                head_ref="feature/eng-9",
                head_sha=THIRD,
                state="open",
                author=OPERATOR_LOGIN,
                title="INFRA-382: rework the reviewer wake",
            )
        },
        list_status=502,
    )
    review_id = await _a_pre_journal_review_over_http(acceptance, http)
    capsys.readouterr()

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0

    assert _pr_close_marker(acceptance, review_id) is None
    [deferral] = _pr_close_deferrals(acceptance, review_id)
    assert deferral["clearing_command"] == render("merge-settle", "--project", "demo")
    assert render("merge-settle", "--project", "demo") in capsys.readouterr().err

    http.list_status = 200
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1
    marker = _pr_close_marker(acceptance, review_id)
    # INFRA-532: found, but no Harness record names it -- never closed.
    assert (marker["outcome"], marker["pr_number"]) == ("not_ours", 305)
    assert http.pulls[305]["state"] == "open"


@pytest.mark.asyncio
async def test_a_discovered_pull_request_opened_by_someone_else_is_never_closed(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-469 correction: GitHub HAS a pull request at the reviewed
    head -- same repository, same branch, same sha -- but no journal row
    names it and GitHub's own answer says a colleague opened it. The
    operator's rule is "we can close our own PRs, just not the PRs of
    others": ZERO GitHub writes (no comment, no PATCH), the pull request
    stays open, and a terminal ``not_ours`` marker names the number and
    the author, never ``no_pull_request``."""

    http = _PullsOverHttp(
        {
            3652: _http_pull(
                3652,
                head_ref="feature/eng-9",
                head_sha=THIRD,
                state="open",
                author="colleague-jo",
                title="ENG-9: my own take on the rework",
                user_id=2002,
            )
        }
    )
    review_id = await _a_pre_journal_review_over_http(acceptance, http)
    capsys.readouterr()

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1

    assert [(method, path) for method, path, _query in http.calls] == [
        ("GET", f"/repos/{REPOSITORY}/pulls")
    ]
    assert not any(method in ("POST", "PATCH") for method, _p, _q in http.calls)
    assert http.pulls[3652]["state"] == "open"
    marker = _pr_close_marker(acceptance, review_id)
    assert (marker["outcome"], marker["pr_number"]) == ("not_ours", 3652)
    assert marker["author"] == "colleague-jo"
    assert "#3652" in marker["detail"] and "colleague-jo" in marker["detail"]
    assert "NOT closed" in marker["detail"]
    assert marker["clearing_step"].startswith("close it by hand if intended")
    err = capsys.readouterr().err
    assert "#3652" in err and "colleague-jo" in err
    assert "close it by hand if intended" in err
    # Terminal: the next pass asks GitHub nothing and writes nothing.
    http.calls.clear()
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert http.calls == []
    assert http.pulls[3652]["state"] == "open"


@pytest.mark.asyncio
async def test_a_discovered_pull_request_with_the_harness_title_is_not_ours(
    acceptance: Acceptance,
) -> None:
    """INFRA-532: the INFRA-469 title leg is retired. A pull request
    carrying exactly the title Harness renders for THIS issue and head
    (``candidate_pull_request_title``) is still only text anyone can
    type; with no Harness record naming it, it is never closed."""

    from hermes_orchestrator.publication_narrative import (
        candidate_pull_request_title,
    )

    http = _PullsOverHttp(
        {
            305: _http_pull(
                305,
                head_ref="feature/eng-9",
                head_sha=THIRD,
                state="open",
                author="harness-publisher[bot]",
                title=candidate_pull_request_title(("ENG-9",), THIRD),
                user_id=3003,
            )
        }
    )
    review_id = await _a_pre_journal_review_over_http(acceptance, http)

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1

    marker = _pr_close_marker(acceptance, review_id)
    assert (marker["outcome"], marker["pr_number"]) == ("not_ours", 305)
    assert http.pulls[305]["state"] == "open"


@pytest.mark.asyncio
async def test_a_listed_pull_request_whose_full_read_404s_defers(
    acceptance: Acceptance,
) -> None:
    """INFRA-469 correction: the list call finds a CLOSED pull request at
    the reviewed head, and the full re-read of it answers 404. That is a
    stale GitHub answer, not proof of absence -- the list just said it
    exists -- so the close DEFERS under the existing budget and is never
    sealed ``no_pull_request``. The next pass, GitHub consistent again,
    settles it."""

    http = _PullsOverHttp(
        {
            305: _http_pull(
                305,
                head_ref="feature/eng-9",
                head_sha=THIRD,
                state="closed",
                author=OPERATOR_LOGIN,
                title="INFRA-382: rework the reviewer wake",
            )
        },
        missing=frozenset({305}),
    )
    review_id = await _a_pre_journal_review_over_http(acceptance, http)

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0

    assert [(method, path) for method, path, _query in http.calls] == [
        ("GET", f"/repos/{REPOSITORY}/pulls"),
        ("GET", f"/repos/{REPOSITORY}/pulls/305"),
    ]
    assert _pr_close_marker(acceptance, review_id) is None
    [deferral] = _pr_close_deferrals(acceptance, review_id)
    assert "404" in deferral["reason"]

    http.missing = frozenset()
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1
    marker = _pr_close_marker(acceptance, review_id)
    # INFRA-532: no Harness record names #305.
    assert (marker["outcome"], marker["pr_number"]) == ("not_ours", 305)


@pytest.mark.asyncio
async def test_a_superseded_review_closes_nothing(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (MAJOR 1): the freshness fence the sibling
    obligation already carried. ``reconcile_pending_pr_closes`` snapshots
    its rows outside any transaction and then spends GitHub round-trips
    per row; a verdict recorded in that window supersedes the row and
    rebinds the branch's pull request to the successor. A stale caller
    must close NOTHING."""

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    record = hermes_orchestrator.reviews._row_to_record(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )
    acceptance.github.close_calls.clear()

    # Exactly what ``record_verdict_in`` does when a newer verdict lands.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'superseded' WHERE review_id = ?",
            (outcome.review_id,),
        )
        connection.execute(
            "DELETE FROM events WHERE event_id = ?",
            (f"event:review.pr_closed:{outcome.review_id}",),
        )

    assert await acceptance.service.close_corrections_pull_request(record) == (
        "superseded"
    )
    assert acceptance.github.close_calls == []
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker["outcome"] == "superseded"
    assert "no longer the issue's current" in marker["detail"]


@pytest.mark.asyncio
async def test_a_pull_request_whose_head_moved_is_not_closed(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (MAJOR 1), second half: even a review that is
    still current does not close a pull request whose LIVE head is no
    longer its reviewed candidate. The head is re-read from GitHub inside
    the close, so the refusal survives any local staleness."""

    from dataclasses import replace as _replace

    from hermes_orchestrator.github import GitHubError

    acceptance.github.close_error = GitHubError("GitHub is unreachable")
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    assert _pr_close_marker(acceptance, outcome.review_id) is None

    # The branch was pushed again and the same pull request now heads a
    # different commit.
    acceptance.github.close_error = None
    acceptance.github.full_pulls[14] = _replace(
        acceptance.github.full_pulls[14], head_sha=GOOD
    )

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1

    assert acceptance.github.full_pulls[14].state == "open"
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker["outcome"] == "head_moved"
    assert f"#14 no longer heads {THIRD}" in marker["detail"]


@pytest.mark.asyncio
async def test_the_close_is_not_repeated_on_a_replayed_return(
    acceptance: Acceptance,
) -> None:
    """Exactly-once. ``reconcile_pending_returns`` and
    ``reconcile_pending_pr_closes`` both re-drive the same review; the
    ``review.pr_closed`` marker means GitHub is never asked twice."""

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    assert len(acceptance.github.close_calls) == 1

    await acceptance.service.reconcile_pending_returns("demo")
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    await acceptance.service.resume_settlements("demo")

    assert len(acceptance.github.close_calls) == 1
    assert _pr_close_marker(acceptance, outcome.review_id)["outcome"] == "closed"


@pytest.mark.asyncio
async def test_an_already_closed_pull_request_settles_the_close_as_success(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 acceptance: already closed is SUCCESS, not an error. The
    operator closed #331..#334 by hand; a verdict recorded after such a
    close must converge, not refuse."""

    from dataclasses import replace as _replace

    from hermes_orchestrator.github import GitHubError

    # The exact shape the operator's hand-closes produced: the automatic
    # close failed, a human closed the pull request in the meantime, and
    # the retry then finds it already closed.
    acceptance.github.close_error = GitHubError("GitHub is unreachable")
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    assert outcome.state == "corrections_required"
    assert _pr_close_marker(acceptance, outcome.review_id) is None

    acceptance.github.close_error = None
    acceptance.github.full_pulls[14] = _replace(
        acceptance.github.full_pulls[14], state="closed"
    )
    acceptance.github.open_pulls = ()

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1

    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker is not None
    assert marker["outcome"] == "already_closed"
    # Success, not an error -- no second deferral was journaled.
    assert len(_pr_close_deferrals(acceptance, outcome.review_id)) == 1


@pytest.mark.asyncio
async def test_a_github_failure_leaves_the_close_retryable_and_names_the_command(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 acceptance: a GitHub failure on the close leaves a
    retryable state with an agent-runnable way forward, and never wedges
    the queue -- the correction itself is still recorded and returned, and
    the exact clearing command is journaled where the failure is."""

    from hermes_orchestrator.github import GitHubError

    acceptance.github.close_error = GitHubError("GitHub is unreachable")

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    # The queue moved on regardless: the verdict is durable and the issue
    # is back with its lead.
    assert outcome.state == "corrections_required"
    assert acceptance.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    # Nothing is marked, so the close still reads as owed.
    assert _pr_close_marker(acceptance, outcome.review_id) is None
    assert acceptance.github.full_pulls[14].state == "open"
    [deferral] = _pr_close_deferrals(acceptance, outcome.review_id)
    assert deferral["pr_number"] == 14
    assert "GitHub is unreachable" in deferral["reason"]
    assert deferral["clearing_command"] == (
        "hermes-orchestrator merge-settle --project demo"
    )
    assert (deferral["attempt"], deferral["abandoned"]) == (1, False)

    # The clearing command, run for real: ``merge-settle --project demo``
    # is exactly ``resume_settlements('demo')``.
    acceptance.github.close_error = None
    await acceptance.service.resume_settlements("demo")

    assert acceptance.github.full_pulls[14].state == "closed"
    assert _pr_close_marker(acceptance, outcome.review_id)["outcome"] == "closed"


@pytest.mark.asyncio
async def test_a_pull_request_github_says_does_not_exist_settles_terminally(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (MAJOR 2): a 404 is GitHub answering
    definitively. Re-driving the identical read can never change it, so
    the close converges on the terminal marker instead of deferring at
    every daemon startup, every intake boundary and every
    ``merge-settle``, for ever."""

    from hermes_orchestrator.github import GitHubPullRequestMissing

    acceptance.github.close_error = GitHubPullRequestMissing(
        "GitHub has no pull request j-paterson/demo #14"
    )

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker["outcome"] == "no_pull_request"
    assert "no pull request" in marker["detail"]
    # Terminal: nothing is deferred and no later pass re-drives it.
    assert _pr_close_deferrals(acceptance, outcome.review_id) == []
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0


@pytest.mark.asyncio
async def test_a_permanent_github_refusal_stops_after_a_bounded_budget(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (MAJOR 2): the wait TERMINATES, and it does
    not write on every tick. A 403 (a token that may read but not write,
    a locked repository) used to defer for ever, appending a fresh event
    and a stderr line at every startup, every Merger intake boundary and
    every ``merge-settle``."""

    from hermes_orchestrator.github import GitHubError

    acceptance.github.close_error = GitHubError(
        "GitHub pull-request close returned status 403"
    )
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    attempts = acceptance.service.PR_CLOSE_MAX_ATTEMPTS
    # The ONE definition of "still owed", read by the sweep's settled
    # count and by ``merge-settle --review``'s exit code (``cli.py``):
    # pin its members so the two cannot drift apart unnoticed.
    # INFRA-469 correction: ``discovery_owed`` (the settlement's
    # credential-free no-number case) is owed too.
    still_owed = frozenset({"deferred", "abandoned", "held", "discovery_owed"})
    assert still_owed == ReviewService.PR_CLOSE_UNSETTLED_OUTCOMES

    # Every automatic pass after the verdict, well past the budget.
    for _ in range(attempts + 4):
        await acceptance.service.resume_settlements("demo")

    deferrals = _pr_close_deferrals(acceptance, outcome.review_id)
    assert len(deferrals) == attempts
    assert [item["attempt"] for item in deferrals] == list(range(1, attempts + 1))
    assert [item["abandoned"] for item in deferrals] == [False] * (attempts - 1) + [
        True
    ]
    # The last one names the command that actually clears it, and that
    # command is a real one.
    command = deferrals[-1]["clearing_command"]
    assert command == (
        "hermes-orchestrator merge-settle --project demo "
        f"--review {outcome.review_id}"
    )
    from hermes_orchestrator.cli import _parser

    parsed = _parser().parse_args(command.split()[1:])
    assert (parsed.command, parsed.project, parsed.review) == (
        "merge-settle",
        "demo",
        outcome.review_id,
    )
    # Abandoned, not closed: the pull request is still open and the
    # close still reads as owed rather than as settled.
    assert _pr_close_marker(acceptance, outcome.review_id) is None
    assert acceptance.github.full_pulls[14].state == "open"
    # INFRA-443 correction (MAJOR E): and the held state is a QUERYABLE
    # ROW an operator sees, not the absence of one. The pull request is
    # still holding the single publication slot, so the intake gate
    # keeps refusing later candidates; a silent wedge is the state the
    # issue's acceptance forbids.
    from hermes_orchestrator.reviews import held_pr_closes

    [entry] = held_pr_closes(acceptance.database, project_key="demo")
    assert (entry.review_id, entry.issue_id) == (outcome.review_id, "ENG-9")
    assert (entry.repository, entry.pr_number) == (REPOSITORY, 14)
    assert entry.state == "abandoned"
    assert entry.clearing_command == command
    assert "403" in entry.reason


@pytest.mark.asyncio
async def test_the_journaled_retry_command_clears_an_abandoned_close(
    acceptance: Acceptance,
) -> None:
    """The clearing command runs in exactly the state it is journaled in
    and clears it: a fresh attempt budget, the identical close re-driven,
    and the automatic passes owning it again afterwards."""

    from hermes_orchestrator.github import GitHubError

    acceptance.github.close_error = GitHubError(
        "GitHub pull-request close returned status 403"
    )
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    for _ in range(acceptance.service.PR_CLOSE_MAX_ATTEMPTS + 2):
        await acceptance.service.resume_settlements("demo")
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0

    # The permission is fixed; the agent runs the journaled command.
    acceptance.github.close_error = None
    assert await acceptance.service.retry_pr_close(outcome.review_id) == "closed"

    assert acceptance.github.full_pulls[14].state == "closed"
    assert _pr_close_marker(acceptance, outcome.review_id)["outcome"] == "closed"
    # And it is a no-op for a review that owes no deferred close.
    assert await acceptance.service.retry_pr_close(outcome.review_id) is None


@pytest.mark.asyncio
async def test_an_aggregate_pull_request_is_never_closed_by_a_corrections_verdict(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-443 acceptance: a pull request referenced by
    ``aggregate_pull_requests`` is NOT closed, and the reason is visible.
    The aggregate pull request belongs to a merge train, not to this one
    candidate; closing it would destroy the train."""

    # Stage the open pull request the designation reads, WITHOUT running
    # the harness's wake registration (``submit`` below owns that).
    acceptance.github.full_pulls[14] = open_pull(
        number=14, head_sha=THIRD, head_ref="feature/eng-9"
    )
    coordinator = AggregatePrCoordinator(
        projects=PROJECTS,
        github=acceptance.github,
        git=acceptance.git,
        database=acceptance.database,
        now=lambda: NOW,
    )
    coordinator.designate("demo", 14, by="operator")

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    assert outcome.state == "corrections_required"
    # Zero writes crossed the GitHub boundary.
    assert acceptance.github.close_calls == []
    assert acceptance.github.full_pulls[14].state == "open"
    # The refusal is visible and names why.
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker is not None
    assert marker["outcome"] == "custody_refused"
    assert "aggregate_pull_requests" in marker["detail"]
    assert f"{REPOSITORY} #14" in marker["detail"]
    # INFRA-443 correction (MINOR m3): the reason is visible without
    # reading the raw events table.
    assert "aggregate_pull_requests" in capsys.readouterr().err
    # The custody row itself is untouched.
    row = acceptance.database.execute(
        "SELECT state, pr_number FROM aggregate_pull_requests WHERE "
        "project_key = 'demo'"
    ).fetchone()
    assert (row["state"], row["pr_number"]) == ("accepting", 14)
    # And a later pass never re-drives it.
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert acceptance.github.close_calls == []


@pytest.mark.asyncio
async def test_a_ci_repair_custody_pull_request_is_never_closed(
    acceptance: Acceptance,
) -> None:
    """The second custody table, proven the same way: a pull request a
    live ``ci_repair_custody`` row holds is refused, zero-write, with the
    table named in the refusal."""

    custody, _founder = await _repair_target(acceptance)
    assert custody.state == "accepting"

    outcome = await acceptance.submit(
        "ENG-9", sha=THIRD, defect=True, pr_number=REPAIR_PR
    )

    assert outcome.state == "corrections_required"
    assert acceptance.github.close_calls == []
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker is not None
    assert marker["outcome"] == "custody_refused"
    assert "ci_repair_custody" in marker["detail"]
    row = acceptance.database.execute(
        "SELECT state FROM ci_repair_custody WHERE project_key = 'demo' "
        "AND pr_number = ?",
        (REPAIR_PR,),
    ).fetchone()
    assert row["state"] == "accepting"


@pytest.mark.asyncio
async def test_two_published_rows_for_one_head_refuse_the_close(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-443 correction (MAJOR A): the publication row's identity is
    FIVE columns -- ``(project_key, repository, head_ref, head_sha,
    base_ref)`` (migration 0121, whose own comment says "the same exact
    head proposed at two different bases is two distinct, unambiguous
    candidates") -- and a review carries no base at all. So when two
    ``published`` rows match this candidate's four known columns, Harness
    cannot know which pull request the reviewed candidate was published
    under, and it must REFUSE rather than pick the most recently updated
    one: the wrong choice closes a live pull request that is not this
    candidate's, irreversibly and unattended."""

    # The same head, proposed at a second base -- recorded through the
    # REAL publication journal, exactly as a retargeted candidate is.
    claim = acceptance.publications.claim(
        "demo",
        REPOSITORY,
        "feature/eng-9",
        THIRD,
        base_ref="polysizer-refactor-2",
        first_event_id="evt-publish-eng-9-second-base",
        request={
            "head_ref": "feature/eng-9",
            "base_ref": "polysizer-refactor-2",
            "head_sha": THIRD,
            "title": "ENG-9 candidate",
            "body": "candidate",
        },
    )
    acceptance.publications.mark_attempted(
        claim.publication.publication_id, token=claim.token
    )
    acceptance.publications.complete(
        claim.publication.publication_id,
        token=claim.token,
        pr_number=800,
        response={"number": 800},
    )

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    assert outcome.state == "corrections_required"
    # ZERO writes crossed the GitHub boundary, and neither pull request
    # was touched.
    assert acceptance.github.close_calls == []
    assert acceptance.github.full_pulls[14].state == "open"
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker is not None
    assert marker["outcome"] == "ambiguous_publication"
    assert "#14" in marker["detail"] and "#800" in marker["detail"]
    assert "main" in marker["detail"]
    assert "polysizer-refactor-2" in marker["detail"]
    # Visible without reading the raw events table, like the custody
    # refusal it is shaped on.
    assert "ambiguous" in capsys.readouterr().err
    # Terminal: a later pass never guesses either.
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert acceptance.github.close_calls == []


@pytest.mark.asyncio
async def test_a_close_is_held_while_the_issue_is_on_an_operator_hold(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (MAJOR B): the close is gated by the SAME
    operator hold that gates its sibling obligation.

    ``_return_corrections_queue_transition`` refuses through
    ``transition_if_in(..., from_states={QUEUED, IN_DEVELOPMENT, REVIEW,
    DONE})``, so an issue an operator has deliberately frozen is left
    alone. An operator freeze that no longer stops an IRREVERSIBLE
    external write would be a decision, not an implementation detail;
    the close waits for the hold to lift instead."""

    from hermes_orchestrator.github import GitHubError

    acceptance.github.close_error = GitHubError("GitHub is unreachable")
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    assert _pr_close_marker(acceptance, outcome.review_id) is None
    assert len(_pr_close_deferrals(acceptance, outcome.review_id)) == 1
    acceptance.github.close_error = None
    acceptance.github.close_calls.clear()

    # An operator freezes the issue before the owed close is re-driven.
    acceptance.queue.transition(
        "ENG-9",
        IssueState.PAUSED,
        actor="operator",
        reason="operator paused the issue during rework",
    )

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0

    # Nothing at all: no GitHub call, no marker, and no deferral counted
    # against the budget, so the hold is not a way to exhaust it.
    assert acceptance.github.close_calls == []
    assert acceptance.github.full_pulls[14].state == "open"
    assert _pr_close_marker(acceptance, outcome.review_id) is None
    assert len(_pr_close_deferrals(acceptance, outcome.review_id)) == 1

    # The hold lifts, and the very next pass closes it.
    acceptance.queue.transition(
        "ENG-9",
        IssueState.IN_DEVELOPMENT,
        actor="operator",
        reason="operator resumed the issue",
    )
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1
    assert acceptance.github.full_pulls[14].state == "closed"
    assert _pr_close_marker(acceptance, outcome.review_id)["outcome"] == "closed"


@pytest.mark.asyncio
async def test_an_administrative_condition_leaves_the_pull_request_open(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (MAJOR C): a verdict whose typed
    ``administrative_condition`` recovery ADOPTS a same-sha fresh attempt
    keeps its pull request open.

    ``CodexMerger._find_administrative_condition`` re-admits the
    identical ``reviewed_sha`` (INFRA-340 Sol correction e64b01cc), and
    that resubmission re-enters publication at the identical
    ``(project, repository, head_ref, head_sha, base_ref)`` identity.
    ``PullRequestPublisher._adopt_published`` re-discovers the pull
    request, ``_publication_eligibility_reason`` answers
    ``pull_request_closed`` for a closed-unmerged pull, and
    ``refuse_published`` writes the TERMINAL ``'refused'`` state -- so
    closing this pull request means the documented recovery can never
    republish."""

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    # Undo the ordinary close so this drives the SAME obligation from a
    # review that carries the typed condition, as production's
    # attestation route leaves it.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_id = ?",
            (f"event:review.pr_closed:{outcome.review_id}",),
        )
    from dataclasses import replace as _replace

    acceptance.github.full_pulls[14] = _replace(
        acceptance.github.full_pulls[14], state="open"
    )
    acceptance.github.close_calls.clear()
    # The production route that sets the typed marker on an existing
    # corrections_required review.
    record = acceptance.service.attest_administrative_condition(
        project_key="demo",
        issue_id="ENG-9",
        review_id=outcome.review_id,
        reviewed_sha=THIRD,
        condition="missing_pull_request",
        reason="the candidate had no pull request when it was reviewed",
    )
    assert record.reason == "administrative_condition:missing_pull_request"

    # The same obligation the verdict's own post-commit effect drives.
    assert await acceptance.service.close_corrections_pull_request(record) == (
        "administrative_condition"
    )

    assert acceptance.github.close_calls == []
    assert acceptance.github.full_pulls[14].state == "open"
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker["outcome"] == "administrative_condition"
    assert "missing_pull_request" in marker["detail"]


def _pr_close_events(acceptance: Acceptance, event_type: str) -> list[Any]:
    rows = acceptance.database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (event_type,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


@pytest.mark.asyncio
async def test_a_review_recorded_before_this_feature_is_closed_on_first_sight(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-443 Reviewer correction ed00673f: a ``corrections_required``
    review recorded BEFORE this feature existed, whose pull request is
    open and not in custody, is closed by Harness itself on the FIRST
    pass -- one GitHub read, no per-row operator command.

    The candidate used to hold every such row as
    ``review.pr_close_not_adopted`` with zero GitHub calls, and nothing
    revisited them: on the live database that was eleven rows, including
    the pull request the ticket was raised for, each needing its own hand
    -run ``merge-settle --project <key> --review <id>``. The adoption
    boundary is deleted; the pre-existing rows take the ORDINARY close
    path, which is itself the one-time GitHub state read the correction
    asked for (404 -> ``no_pull_request``, closed/merged ->
    ``already_closed``, open + custody -> ``custody_refused``, open +
    non-custody -> comment + PATCH under the reviewed-sha head fence).

    The shape staged here is exactly the live pre-existing one and
    exactly what the deleted predicate keyed on: a durable
    ``review.return_pending`` intent, no ``review.pr_closed`` marker, no
    deferral on record and no operator grant.

    TWO of them, on two issues and two pull requests, because the
    correction's claim is that ONE pass settles them ALL -- the live
    backlog was eleven rows, not one. A per-row ``continue``, an early
    return after the first settlement, or a preview loop that names only
    the head of ``planned`` would leave every single-row assertion in
    this file green, so the multi-row pass is asserted here directly:
    the count is ``2``, BOTH pull requests are PATCHed, and the preview
    names BOTH numbers.
    """

    from hermes_orchestrator.reviews import held_pr_closes

    first = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    second = await acceptance.submit("ENG-10", sha=GOOD, defect=True, pr_number=15)
    for review_id in (first.review_id, second.review_id):
        with acceptance.database.transaction() as connection:
            connection.execute(
                "DELETE FROM events WHERE event_id = ?",
                (f"event:review.pr_closed:{review_id}",),
            )
    # ``Acceptance.prepare`` rebuilds the fake's pull-request state per
    # submission, so both pull requests are restaged here as the live
    # pair they model: open, on their own branches, each at the head its
    # own review was recorded against.
    acceptance.github.full_pulls = {
        14: open_pull(number=14, head_sha=THIRD, head_ref="feature/eng-9"),
        15: open_pull(number=15, head_sha=GOOD, head_ref="feature/eng-10"),
    }
    acceptance.github.open_pulls = (
        open_summary(number=14, head_sha=THIRD, head_ref="feature/eng-9"),
        open_summary(number=15, head_sha=GOOD, head_ref="feature/eng-10"),
    )
    acceptance.github.close_calls.clear()
    capsys.readouterr()

    # ONE pass, BOTH rows.
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 2

    # The ordinary close, for rows the boundary used to hold: the
    # comment, then the PATCH, against each candidate's reviewed head.
    # The selector imposes no order, so compare the pair, not a sequence.
    assert sorted(acceptance.github.close_calls) == [
        (
            REPOSITORY,
            14,
            hermes_orchestrator.reviews.CORRECTIONS_CLOSE_COMMENT,
        ),
        (
            REPOSITORY,
            15,
            hermes_orchestrator.reviews.CORRECTIONS_CLOSE_COMMENT,
        ),
    ]
    assert acceptance.github.full_pulls[14].state == "closed"
    assert acceptance.github.full_pulls[15].state == "closed"
    assert _pr_close_marker(acceptance, first.review_id)["outcome"] == "closed"
    assert _pr_close_marker(acceptance, second.review_id)["outcome"] == "closed"
    # ...and the publication slot the next candidate needs is free.
    assert acceptance.github.list_open_pulls(REPOSITORY, base="main") == ()
    # Nothing is left for an operator to run, and nothing is held.
    assert held_pr_closes(acceptance.database) == ()
    # The preview names EVERY pull request it is about to consider,
    # before the first write -- not just the first row of the batch.
    preview = capsys.readouterr().err
    assert f"{REPOSITORY} #14" in preview
    assert f"{REPOSITORY} #15" in preview

    # And the pass is exhaustive, not merely plural: nothing is owed
    # afterwards and the next pass writes nothing at all.
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0


@pytest.mark.asyncio
async def test_a_pre_existing_review_whose_pull_is_closed_settles_terminally(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-443 Reviewer correction ed00673f: a pre-existing row whose
    pull request GitHub already reports CLOSED settles terminally on the
    first pass, prints nothing on any later pass, and is never listed by
    ``status`` as a held close.

    This is the live majority: of the eleven rows the deleted adoption
    boundary held, ten were pull requests an operator had already closed
    by hand. The candidate reported all ten in ``hermes-orchestrator
    status`` as "held pull-request closes" indefinitely and printed one
    ``publication-slot close considering ...`` line for each on every
    later pass -- daemon start, every Merger intake boundary, every
    ``merge-settle``. One GitHub read settles each of them as
    ``already_closed`` instead, which is SUCCESS, and the terminal
    ``review.pr_closed`` marker then takes the row out of the sweep's own
    selector, so the preview line and the status row both stop.
    """

    from dataclasses import replace as _replace

    from hermes_orchestrator.reviews import held_pr_closes

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_id = ?",
            (f"event:review.pr_closed:{outcome.review_id}",),
        )
    # The pull request an operator closed by hand, days ago.
    acceptance.github.full_pulls[14] = _replace(
        acceptance.github.full_pulls[14], state="closed"
    )
    acceptance.github.open_pulls = ()
    acceptance.github.close_calls.clear()
    acceptance.github.get_calls.clear()
    capsys.readouterr()

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1

    # Terminal, and a SUCCESS: ONE GitHub state read for the row, no
    # write across the mutation boundary, no deferral counted.
    marker = _pr_close_marker(acceptance, outcome.review_id)
    assert marker["outcome"] == "already_closed"
    assert marker["pr_number"] == 14
    # The READ itself, as the fake records it where the real client
    # makes it -- ``close_pull_request`` GETs the live pull request
    # first and ``already_closed`` returns from there, posting no
    # comment and issuing no ``PATCH`` (``github.py``
    # ``close_pull_request``; the zero-write half is proved at the
    # transport in ``tests/test_github.py``). Exactly one read, for the
    # one row.
    assert acceptance.github.get_calls == [(REPOSITORY, 14)]
    assert _pr_close_deferrals(acceptance, outcome.review_id) == []
    # ``status`` never lists a closed pull request as a held close.
    assert held_pr_closes(acceptance.database) == ()
    acceptance.github.close_calls.clear()
    acceptance.github.get_calls.clear()
    capsys.readouterr()

    # And every later pass is silent: no line, no event, no GitHub call.
    for _ in range(3):
        assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert capsys.readouterr().err == ""
    assert acceptance.github.get_calls == []
    assert acceptance.github.close_calls == []
    assert len(_pr_close_events(acceptance, "review.pr_closed")) == 1
    assert held_pr_closes(acceptance.database) == ()


@pytest.mark.asyncio
async def test_an_abandoned_close_is_a_queryable_row_in_the_status_surface(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (MAJOR E): the bound leaves a TERMINAL,
    QUERYABLE marker, not an absence.

    Before this correction the pass simply ``continue``d at the bound:
    no call, no event, no output, and the three ``pr_close*`` event types
    were read by nothing outside ``reviews.py``. The pull request stayed
    open, the single-open-PR intake gate kept refusing every later
    candidate, and the queue was wedged exactly as before -- silently --
    contradicting the issue's acceptance that a failure never wedges the
    queue."""

    from hermes_orchestrator.github import GitHubError
    from hermes_orchestrator.reviews import held_pr_closes

    acceptance.github.close_error = GitHubError(
        "GitHub pull-request close returned status 403"
    )
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    for _ in range(acceptance.service.PR_CLOSE_MAX_ATTEMPTS + 4):
        await acceptance.service.resume_settlements("demo")

    [abandoned] = _pr_close_events(acceptance, "review.pr_close_abandoned")
    assert (abandoned["issue_id"], abandoned["pr_number"]) == ("ENG-9", 14)
    assert abandoned["outcome"] == "abandoned"
    assert abandoned["attempts"] == acceptance.service.PR_CLOSE_MAX_ATTEMPTS
    assert abandoned["clearing_command"] == (
        "hermes-orchestrator merge-settle --project demo "
        f"--review {outcome.review_id}"
    )
    # The operator's status surface lists it -- the state is a row, not
    # the absence of one.
    [entry] = held_pr_closes(acceptance.database)
    assert (entry.issue_id, entry.repository, entry.pr_number) == (
        "ENG-9",
        REPOSITORY,
        14,
    )
    assert entry.state == "abandoned"
    assert entry.clearing_command == abandoned["clearing_command"]
    assert held_pr_closes(acceptance.database, project_key="other") == ()

    # The retry command clears the marker as well as the budget.
    acceptance.github.close_error = None
    assert await acceptance.service.retry_pr_close(outcome.review_id) == "closed"
    assert held_pr_closes(acceptance.database) == ()


@pytest.mark.asyncio
async def test_a_second_retry_grant_resets_the_budget_like_the_first(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (round 3 MAJOR 3): the retry grant's event id
    must be unique PER GRANT, not per (budget, hold) pair.

    The automatic passes stop at ``PR_CLOSE_MAX_ATTEMPTS``, so ``granted``
    is deterministically 5 at EVERY abandonment and the hold flag is
    deterministically 0. An id keyed on those two values therefore
    collides on the second grant, ``suppress(IntegrityError)`` swallows
    it, and the budget is never reset: the row never returns to automatic
    ownership and the journaled promise "grants a fresh budget and
    re-drives" is false from the second grant on. The id carries the
    GRANT NUMBER, exactly as the terminal abandoned marker already does.
    """

    from hermes_orchestrator.github import GitHubError

    acceptance.github.close_error = GitHubError(
        "GitHub pull-request close returned status 403"
    )
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)

    async def _spend_the_budget() -> None:
        for _ in range(acceptance.service.PR_CLOSE_MAX_ATTEMPTS + 2):
            await acceptance.service.reconcile_pending_pr_closes("demo")

    await _spend_the_budget()
    assert len(_pr_close_events(acceptance, "review.pr_close_abandoned")) == 1

    # Grant one: the budget resets, so this attempt is a DEFERRAL.
    assert await acceptance.service.retry_pr_close(outcome.review_id) == "deferred"
    assert len(_pr_close_events(acceptance, "review.pr_close_retry")) == 1

    await _spend_the_budget()
    assert len(_pr_close_events(acceptance, "review.pr_close_abandoned")) == 2

    # Grant two, whose (granted, hold) pair is identical to grant one's.
    # It must be written, and it must reset the budget the same way.
    assert await acceptance.service.retry_pr_close(outcome.review_id) == "deferred"
    assert len(_pr_close_events(acceptance, "review.pr_close_retry")) == 2

    # And the row is back under AUTOMATIC ownership: the very next sweep
    # attempts it again rather than skipping an exhausted budget.
    acceptance.github.close_error = None
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 1
    assert acceptance.github.full_pulls[14].state == "closed"
    assert _pr_close_marker(acceptance, outcome.review_id)["outcome"] == "closed"


@pytest.mark.asyncio
async def test_the_pending_return_replay_closes_the_publication_slot_too(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-443: the close is owed by the CLOSE, not by one of its two
    callers, so the pending-RETURN replay drives it as well.

    ``resume_settlements`` runs ``reconcile_pending_returns`` seven lines
    BEFORE ``reconcile_pending_pr_closes``, and that pass reaches the
    identical close through ``return_corrections_to_lead``. A review that
    crashed between its settlement commit and its post-commit effects has
    a ``review.return_pending`` intent and NO ``review.returned`` marker,
    so the earlier pass owns it: both halves of the settlement -- the
    queue return and the publication-slot close -- must come back on that
    pass alone.

    INFRA-443 Reviewer correction ed00673f: this test used to assert that
    the same shape was HELD as ``not_adopted`` when the review predated
    the adoption boundary. The boundary is deleted, so what it now
    asserts is the property that survives it: this caller closes.
    """

    from dataclasses import replace as _replace

    from hermes_orchestrator.reviews import held_pr_closes

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    # Exactly the crash shape: the verdict and its return_pending intent
    # are durable, and NEITHER post-commit effect ran.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_id IN (?, ?)",
            (
                f"event:review.pr_closed:{outcome.review_id}",
                f"event:review.returned:{outcome.review_id}",
            ),
        )
    acceptance.github.full_pulls[14] = _replace(
        acceptance.github.full_pulls[14], state="open"
    )
    acceptance.github.close_calls.clear()
    capsys.readouterr()

    # The OTHER caller, on its own, with no sweep in front of it.
    assert await acceptance.service.reconcile_pending_returns("demo") == 1

    # Both halves came back: the reversible one and the irreversible one.
    assert acceptance.database.execute(
        "SELECT 1 FROM events WHERE event_id = ?",
        (f"event:review.returned:{outcome.review_id}",),
    ).fetchone() is not None
    assert acceptance.github.close_calls == [
        (
            REPOSITORY,
            14,
            hermes_orchestrator.reviews.CORRECTIONS_CLOSE_COMMENT,
        )
    ]
    assert acceptance.github.full_pulls[14].state == "closed"
    assert _pr_close_marker(acceptance, outcome.review_id)["outcome"] == "closed"
    assert held_pr_closes(acceptance.database) == ()

    # Replay-safe: the marker is the exactly-once fence, so the sweep
    # that follows on the same ``resume_settlements`` closes nothing.
    acceptance.github.close_calls.clear()
    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert acceptance.github.close_calls == []


@pytest.mark.asyncio
async def test_an_operator_hold_on_the_close_is_a_row_with_a_command(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (round 3 MAJOR 2): the ``held`` outcome must
    not be an ABSENCE.

    The hold wrote nothing, ``held_pr_closes`` projected only the two
    terminal hold events, and ``retry_pr_close`` refused a row that has
    neither -- so an operator-paused issue left a real pull request open
    holding the single publication slot with NO row and NO command,
    while the sibling obligation had already terminalized its own half as
    ``superseded``, so nothing would ever re-drive it. That is the silent
    wedge the issue's acceptance forbids, and this project's operator
    rule requires every fail-closed state to have a clearing command
    that works IN that state. The retry grant is that command: it is the
    operator's explicit go-ahead for this one review, so it overrides the
    hold Harness placed on their behalf.
    """

    from hermes_orchestrator.github import GitHubError
    from hermes_orchestrator.reviews import held_pr_closes

    acceptance.github.close_error = GitHubError("GitHub is unreachable")
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    acceptance.github.close_error = None
    acceptance.github.close_calls.clear()
    acceptance.queue.transition(
        "ENG-9",
        IssueState.PAUSED,
        actor="operator",
        reason="operator paused the issue during rework",
    )

    assert await acceptance.service.reconcile_pending_pr_closes("demo") == 0
    assert acceptance.github.full_pulls[14].state == "open"

    # The held slot is a QUERYABLE row naming the pull request that
    # holds it, the hold, and the command that clears it.
    [entry] = held_pr_closes(acceptance.database, project_key="demo")
    assert (entry.issue_id, entry.repository, entry.pr_number) == (
        "ENG-9",
        REPOSITORY,
        14,
    )
    assert entry.state == "operator_hold"
    assert "paused" in (entry.reason or "")
    assert entry.clearing_command == (
        "hermes-orchestrator merge-settle --project demo "
        f"--review {outcome.review_id}"
    )
    assert held_pr_closes(acceptance.database, project_key="other") == ()

    # ...and the command works IN that state, without lifting the hold
    # on the issue itself.
    assert await acceptance.service.retry_pr_close(outcome.review_id) == "closed"
    assert acceptance.github.full_pulls[14].state == "closed"
    assert acceptance.queue.get("ENG-9").state is IssueState.PAUSED
    assert held_pr_closes(acceptance.database) == ()


@pytest.mark.asyncio
async def test_an_ambiguous_refusal_is_visible_and_has_a_way_back(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (round 3 MAJOR 4): ``ambiguous_publication``
    left a real pull request open holding the single publication slot
    while writing the terminal ``review.pr_closed`` marker -- which
    excluded the row from the sweep, from ``held_pr_closes`` AND from
    ``retry_pr_close``. No surface and no way out.

    It is now projected, and an operator grant re-drives it. The
    ambiguity itself is NOT overridden by the grant -- a grant cannot
    answer which base this candidate was published at, and closing the
    wrong pull request is irreversible -- so the re-drive refuses again
    with zero GitHub calls until the publication journal is repaired.
    """

    from hermes_orchestrator.reviews import held_pr_closes

    claim = acceptance.publications.claim(
        "demo",
        REPOSITORY,
        "feature/eng-9",
        THIRD,
        base_ref="polysizer-refactor-2",
        first_event_id="evt-publish-eng-9-second-base",
        request={
            "head_ref": "feature/eng-9",
            "base_ref": "polysizer-refactor-2",
            "head_sha": THIRD,
            "title": "ENG-9 candidate",
            "body": "candidate",
        },
    )
    acceptance.publications.mark_attempted(
        claim.publication.publication_id, token=claim.token
    )
    acceptance.publications.complete(
        claim.publication.publication_id,
        token=claim.token,
        pr_number=800,
        response={"number": 800},
    )
    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    assert _pr_close_marker(acceptance, outcome.review_id)["outcome"] == (
        "ambiguous_publication"
    )

    [entry] = held_pr_closes(acceptance.database)
    assert (entry.issue_id, entry.state) == ("ENG-9", "ambiguous_publication")
    assert "#14" in (entry.reason or "") and "#800" in (entry.reason or "")
    assert entry.clearing_command == (
        "hermes-orchestrator merge-settle --project demo "
        f"--review {outcome.review_id}"
    )

    # The grant re-drives, and while the ambiguity stands it refuses
    # again -- zero GitHub calls -- and stays visible.
    acceptance.github.close_calls.clear()
    assert await acceptance.service.retry_pr_close(outcome.review_id) == (
        "ambiguous_publication"
    )
    assert acceptance.github.close_calls == []
    assert [item.state for item in held_pr_closes(acceptance.database)] == [
        "ambiguous_publication"
    ]

    # Repair the publication journal, and the same command closes it.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE candidate_pull_requests SET state = 'refused' "
            "WHERE pr_number = 800"
        )
    assert await acceptance.service.retry_pr_close(outcome.review_id) == "closed"
    assert acceptance.github.full_pulls[14].state == "closed"
    assert held_pr_closes(acceptance.database) == ()


@pytest.mark.asyncio
async def test_an_administrative_condition_is_visible_and_has_a_way_back(
    acceptance: Acceptance,
) -> None:
    """INFRA-443 correction (round 3 MAJOR 4): the same gap for
    ``administrative_condition``.

    Harness correctly keeps the pull request open for the same-head
    re-admission, but ``_reprove_administrative_condition`` fails closed
    on any exception, so a re-admission that never proves leaked the
    single publication slot permanently and silently. The hold is now
    projected, and the operator's explicit grant overrides it -- at that
    point the operator, not automation, has decided the re-admission is
    not coming.
    """

    from dataclasses import replace as _replace

    from hermes_orchestrator.reviews import held_pr_closes

    outcome = await acceptance.submit("ENG-9", sha=THIRD, defect=True)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "DELETE FROM events WHERE event_id = ?",
            (f"event:review.pr_closed:{outcome.review_id}",),
        )
    acceptance.github.full_pulls[14] = _replace(
        acceptance.github.full_pulls[14], state="open"
    )
    acceptance.github.close_calls.clear()
    record = acceptance.service.attest_administrative_condition(
        project_key="demo",
        issue_id="ENG-9",
        review_id=outcome.review_id,
        reviewed_sha=THIRD,
        condition="missing_pull_request",
        reason="the candidate had no pull request when it was reviewed",
    )
    assert await acceptance.service.close_corrections_pull_request(record) == (
        "administrative_condition"
    )

    [entry] = held_pr_closes(acceptance.database)
    assert (entry.issue_id, entry.pr_number, entry.state) == (
        "ENG-9",
        14,
        "administrative_condition",
    )
    assert "missing_pull_request" in (entry.reason or "")
    assert entry.clearing_command == (
        "hermes-orchestrator merge-settle --project demo "
        f"--review {outcome.review_id}"
    )

    # The grant is the operator's decision that the re-admission is not
    # coming, so it closes.
    assert await acceptance.service.retry_pr_close(outcome.review_id) == "closed"
    assert acceptance.github.full_pulls[14].state == "closed"
    assert held_pr_closes(acceptance.database) == ()
