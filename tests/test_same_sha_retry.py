"""INFRA-340: accepted candidate deferred by no-CI window, same-SHA retry.

Live INFRA-346 evidence, 2026-09-15: the Merger independently accepted a
candidate and opened its pull request, but the guarded settlement that
frees a merged candidate's worktree lease released the original wake as
``deferred`` because two healthy no-CI merges still occupied the
two-slot unresolved merge window (``CiWindow.max_unresolved``, see
``MergeWindowExhausted`` in ``emission.py``). The documented recovery --
a fresh-event ``candidate submit`` retry of the exact same, unchanged
candidate sha -- then hit ``RolePackageConflict``: the retry's own
event id and the orchestrator's own advanced runtime revision did not
match the candidate's already-captured provenance, so it was refused
outright. That is a partially successful retry, not a verified
handoff.

This module composes the real ``CandidateEmitter``, ``CiWindow``,
``CircleCiIntakeGate``, ``CiSettlementTick``, and ``RolePackageStore``
-- exactly like ``tests/test_emission.py`` and ``tests/test_ci_window.py``
do -- against one disposable ``Database``, to:

1. reproduce the window-capacity defect: two no-CI merges leave
   ``CiWindow.has_capacity`` false (the exact predicate the guarded
   release path -- ``ReviewService``'s merge-settlement gate,
   ``reviews.py`` around ``if not self._window.has_capacity(...)`` --
   reads with no reconciliation of its own), and prove the ORDINARY
   periodic ``CiSettlementTick`` tick, not any operator or Helper
   action, resolves them with zero CircleCI calls and frees the
   window;
2. reproduce the provenance defect directly against
   ``RolePackageStore.record_provenance_in`` and prove the same-sha,
   same-implementer retry is admitted as an additive delivery ATTEMPT
   rather than refused, while a genuinely different implementer
   identity for the same sha still conflicts;
3. prove the ordinary route end-to-end: after the window frees, a
   plain re-``emit`` of the unchanged candidate (exactly what
   ``candidate submit INFRA-346`` does) is admitted and delivered
   through ``CandidateEmitter`` with no special resubmission
   machinery, the original provenance is never rewritten, and no
   second pull request or SHA churn is implied by anything recorded.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.ci_window import CircleCiIntakeGate, CiWindow
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.role_packages import (
    AttributionContext,
    RolePackageConflict,
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_emission import FakeDeliverer, clean_git

REPOSITORY = "j-paterson/demo"
# Stands in for the live evidence sha (3219040cf4eb...), padded to a
# well-formed 40-hex candidate identity.
CANDIDATE_SHA = ("3219040cf4eb" * 4)[:40]
BASE = "4" * 40
ORIGINAL_STAMP = datetime(2026, 9, 15, 7, 44, 43, tzinfo=UTC)
RETRY_STAMP = datetime(2026, 9, 15, 8, 14, 30, tzinfo=UTC)


@dataclass
class Clock:
    value: datetime

    def now(self) -> datetime:
        return self.value

    def set(self, value: datetime) -> None:
        self.value = value


@dataclass
class NeverCalledStatusPort:
    """A CI status port that fails the test if CircleCI is ever
    consulted -- policy 'none' items must resolve with ZERO CI calls."""

    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def check(self, project_slug: str, branch: str, merge_sha: str):
        self.calls.append((project_slug, branch, merge_sha))
        raise AssertionError(
            "CircleCI must never be consulted for a policy 'none' project"
        )


def _package_snapshot(package_id: str, *, role: str = "implementer"):
    return resolve_snapshot(
        RolePackageSource(
            package_id=package_id,
            role=role,
            instructions="do the work",
            required_skills=(),
            optional_skills=(),
            goal="ship it",
            policy={},
            binding={},
        )
    )


def _occupying_merge(merge_sha: str, pr_number: int, issue: str) -> ProvenMerge:
    """A healthy, already-merged, no-CI candidate occupying one window
    slot -- stands in for PR265/PR266 in the live evidence."""

    return ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=pr_number,
        candidate_sha=f"{issue.lower()}" + "0" * (40 - len(issue)),
        candidate_branch=f"feature/{issue.lower()}",
        merge_sha=merge_sha,
        integration_branch="main",
        relation="reviewed_tree_equivalent",
    )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def clock() -> Clock:
    return Clock(ORIGINAL_STAMP)


@pytest.fixture
def status_port() -> NeverCalledStatusPort:
    return NeverCalledStatusPort()


@pytest.fixture
def window(
    database: Database, status_port: NeverCalledStatusPort, clock: Clock
) -> CiWindow:
    # Wired to the SAME 'none' policy an emitter/settlement composition
    # shares in production (``merge_flow.build_merge_flow`` wires both
    # from the one ``settings.projects[project_key].ci`` source).
    return CiWindow(
        database=database,
        status=status_port,
        max_unresolved=2,
        now=clock.now,
        ci_policy=lambda _project_key: "none",
    )


@pytest.fixture
def store(database: Database) -> RolePackageStore:
    return RolePackageStore(database)


@dataclass
class Runtime:
    """Mutable 'live' runtime context an ``AttributionContext`` resolver
    reads -- models the orchestrator's own software revision advancing
    between the original emission and the operator's later retry."""

    software_revision: str = "c90655a"


def _emitter(
    tmp_path: Path,
    *,
    window: CiWindow,
    store: RolePackageStore,
    runtime: Runtime,
    clock: Clock,
    delivery: FakeDeliverer,
) -> CandidateEmitter:
    root = tmp_path / "manifests"
    root.mkdir(exist_ok=True)
    return CandidateEmitter(
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=tmp_path,
                integration_branch="main",
                github_repo=REPOSITORY,
            )
        },
        git=clean_git(head=CANDIDATE_SHA, branch="feature/infra-346"),
        manifest_root=root,
        delivery=delivery,
        now=clock.now,
        intake_gate=CircleCiIntakeGate(window),
        provenance_store=store,
        implementer_seat=lambda project_key, issue_id: ("cell-1", 1),
        reviewer_ref=lambda project_key: "thr_sol:1",
        attribution_context=lambda project_key: AttributionContext(
            software_revision=runtime.software_revision,
            policy={"max_slices": 6},
            experiment_id="exp-1",
            variant_id="variant-a",
        ),
    )


@pytest.mark.asyncio
async def test_same_sha_retry_converges_through_the_ordinary_route(
    tmp_path: Path,
    database: Database,
    window: CiWindow,
    store: RolePackageStore,
    status_port: NeverCalledStatusPort,
    clock: Clock,
) -> None:
    implementer_snapshot = _package_snapshot("implementer-v1")
    merger_snapshot = _package_snapshot("merger-v1", role="merger")
    store.bind("cell-1", 1, implementer_snapshot)
    store.bind("thr_sol", 1, merger_snapshot)

    runtime = Runtime(software_revision="c90655a")
    delivery = FakeDeliverer()
    emitter = _emitter(
        tmp_path, window=window, store=store, runtime=runtime, clock=clock,
        delivery=delivery,
    )

    # --- candidate C's original, successful emission -------------------
    original = await emitter.emit(
        "demo", "INFRA-346", verification=(("pytest", "ok"),)
    )
    assert original.intake == "clear"
    assert original.delivery.delivered is True
    assert original.event.candidate_sha == CANDIDATE_SHA

    original_provenance = store.provenance(CANDIDATE_SHA, "demo", "INFRA-346")
    assert original_provenance is not None
    assert original_provenance.capture_state == "captured"
    assert original_provenance.event_id == original.event.event_id
    assert original_provenance.software_revision == "c90655a"

    # --- two healthy no-CI merges occupy the window (PR265/PR266) ------
    window.record_merge(_occupying_merge("aa" * 20, 265, "INFRA-265"))
    window.record_merge(_occupying_merge("bb" * 20, 266, "INFRA-266"))

    # Reproduction (item 1): the guarded release/settlement gate reads
    # capacity directly (``reviews.py``'s merge-settlement path: ``if
    # not self._window.has_capacity(...): ... state="deferred"``) with
    # NO reconciliation of its own -- so even though both occupying
    # merges are trivially resolvable under policy 'none', the window
    # reads full and that gate would defer the accepted successor.
    assert window.has_capacity("demo") is False

    # --- fix B: the ORDINARY periodic tick frees the window -------------
    # No candidate submission, no operator action, no Helper
    # resubmission -- just the daemon's own periodic CI settlement tick.
    tick = CiSettlementTick(
        projects={"demo": _project_config()},
        window=window,
        reviews=_reviews_stub(),
        repairs=_NullRepairPort(),
        delivery=_NullDeliveryPort(),
        ci_policy=lambda _project_key: "none",
        now=clock.now,
    )
    report = await tick.tick_project("demo")
    assert set(report.resolved) == {"aa" * 20, "bb" * 20}
    assert status_port.calls == []  # zero CircleCI calls
    assert window.has_capacity("demo") is True

    # --- the operator's documented same-sha retry -----------------------
    clock.set(RETRY_STAMP)
    runtime.software_revision = "fc677d6"  # the orchestrator's own runtime advanced
    retried = await emitter.emit(
        "demo", "INFRA-346", verification=(("pytest", "ok"),)
    )

    # The ordinary route resumed and completed with no special recovery:
    # a plain re-emit of the SAME candidate, admitted and delivered.
    assert retried.intake == "clear"
    assert retried.delivery.delivered is True
    assert retried.event.candidate_sha == CANDIDATE_SHA  # no SHA churn
    assert retried.event.event_id != original.event.event_id  # a fresh event

    # The immutable provenance is never rewritten by the retry.
    unchanged = store.provenance(CANDIDATE_SHA, "demo", "INFRA-346")
    assert unchanged == original_provenance
    assert unchanged.event_id == original.event.event_id
    assert unchanged.software_revision == "c90655a"

    # The retry is durably recorded as an additive attempt -- a
    # verified handoff, not a silently dropped one.
    attempts = store.attempts(CANDIDATE_SHA, "demo", "INFRA-346")
    assert [attempt.event_id for attempt in attempts] == [
        original.event.event_id,
        retried.event.event_id,
    ]
    assert attempts[0].software_revision == "c90655a"
    assert attempts[1].software_revision == "fc677d6"

    # Exactly one delivered wake per attempt -- no extra PR is implied.
    assert len(delivery.events) == 2


@pytest.mark.asyncio
async def test_a_different_implementer_identity_for_the_same_sha_still_conflicts(
    tmp_path: Path,
    database: Database,
    window: CiWindow,
    store: RolePackageStore,
    clock: Clock,
) -> None:
    """INFRA-340 narrows the conflict predicate to identity -- it never
    removes it. A genuinely different producer for the same candidate
    sha (not merely a later attempt by the same seat) is still refused,
    and the original row stays untouched."""

    implementer_snapshot = _package_snapshot("implementer-v1")
    other_snapshot = _package_snapshot("implementer-v2")
    merger_snapshot = _package_snapshot("merger-v1", role="merger")
    store.bind("cell-1", 1, implementer_snapshot)
    store.bind("cell-9", 1, other_snapshot)
    store.bind("thr_sol", 1, merger_snapshot)

    runtime = Runtime()
    delivery = FakeDeliverer()
    emitter = _emitter(
        tmp_path, window=window, store=store, runtime=runtime, clock=clock,
        delivery=delivery,
    )
    original = await emitter.emit(
        "demo", "INFRA-346", verification=(("pytest", "ok"),)
    )
    original_provenance = store.provenance(CANDIDATE_SHA, "demo", "INFRA-346")
    assert original_provenance is not None

    with pytest.raises(RolePackageConflict):
        store.record_provenance(
            candidate_sha=CANDIDATE_SHA,
            project_key="demo",
            issue_id="INFRA-346",
            event_id="some-other-event",
            implementer_seat_id="cell-9",  # a different producer seat
            implementer_generation=1,
            implementer_package_hash=other_snapshot.content_hash,
            merger_thread_id="thr_sol",
            merger_generation=1,
            merger_package_hash=merger_snapshot.content_hash,
            software_revision="fc677d6",
        )

    assert store.provenance(CANDIDATE_SHA, "demo", "INFRA-346") == original_provenance
    assert original.event.candidate_sha == CANDIDATE_SHA


@pytest.mark.asyncio
async def test_window_resolution_survives_a_simulated_restart(
    database: Database, status_port: NeverCalledStatusPort
) -> None:
    """State/event obligations stay atomic: once the ordinary tick
    commits its resolution, a freshly constructed ``CiWindow`` /
    ``CiSettlementTick`` pair reading the SAME durable database (a
    simulated process restart) sees the identical, already-resolved
    state and converges with no further writes and no double
    resolution."""

    clock = Clock(ORIGINAL_STAMP)
    first_window = CiWindow(
        database=database,
        status=status_port,
        max_unresolved=2,
        now=clock.now,
        ci_policy=lambda _project_key: "none",
    )
    first_window.record_merge(_occupying_merge("cc" * 20, 265, "INFRA-265"))
    first_window.record_merge(_occupying_merge("dd" * 20, 266, "INFRA-266"))
    assert first_window.has_capacity("demo") is False

    first_tick = CiSettlementTick(
        projects={"demo": _project_config()},
        window=first_window,
        reviews=_reviews_stub(),
        repairs=_NullRepairPort(),
        delivery=_NullDeliveryPort(),
        ci_policy=lambda _project_key: "none",
        now=clock.now,
    )
    first_report = await first_tick.tick_project("demo")
    assert set(first_report.resolved) == {"cc" * 20, "dd" * 20}
    events_after_first = database.scalar("SELECT COUNT(*) FROM events")

    # Simulated restart: brand-new objects, same durable database.
    restarted_window = CiWindow(
        database=database,
        status=status_port,
        max_unresolved=2,
        now=clock.now,
        ci_policy=lambda _project_key: "none",
    )
    assert restarted_window.has_capacity("demo") is True
    restarted_tick = CiSettlementTick(
        projects={"demo": _project_config()},
        window=restarted_window,
        reviews=_reviews_stub(),
        repairs=_NullRepairPort(),
        delivery=_NullDeliveryPort(),
        ci_policy=lambda _project_key: "none",
        now=clock.now,
    )
    second_report = await restarted_tick.tick_project("demo")
    assert second_report.resolved == ()
    assert second_report.reason == "policy_none"
    assert database.scalar("SELECT COUNT(*) FROM events") == events_after_first


def _project_config() -> ProjectConfig:
    return ProjectConfig(
        linear_team="infrastructure",
        repo_path=Path("/tmp/demo-repo"),
        integration_branch="main",
        github_repo=REPOSITORY,
    )


class _NullRepairPort:
    def register_ci_repair(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("policy 'none' never registers a CI repair")

    def pending_ci_repairs(self, project_key: str) -> tuple[object, ...]:
        return ()

    def delivered_ci_repairs(self, project_key: str) -> tuple[object, ...]:
        return ()

    def ci_repair_wake(self, project_key: str, merge_sha: str) -> object | None:
        return None

    def ready_binding(self, project_key: str) -> tuple[str, int] | None:
        return None

    def reopen_ci_repair_for_live_binding(
        self, *args: object, **kwargs: object
    ) -> bool:
        return False

    def retire_ci_repair(self, *args: object, **kwargs: object) -> bool:
        return False


class _NullDeliveryPort:
    async def deliver_ci_repair(self, project_key: str, wake: object) -> object:
        raise AssertionError("policy 'none' never delivers a CI repair wake")


class _NullReviews:
    """Minimal ``ReviewService``-shaped stand-in: policy 'none' never has
    a review sitting in 'merged' state waiting on CI, so
    ``settle_ci_outcomes_report`` is always a no-op for it."""

    def settle_ci_outcomes_report(self, project_key: str):
        from hermes_orchestrator.reviews import CiSettlementOutcome

        return CiSettlementOutcome(settled=(), blocked=())


def _reviews_stub() -> _NullReviews:
    return _NullReviews()


# -- INFRA-340 Sol correction e64b01cc: the CodexMerger/register_wake/
# review-settlement boundary itself -- the live INFRA-347 shape: a
# COMPLETED wake and a corrections_required review for an administrative
# missing-pull-request condition, recovered by a fresh same-sha event
# once the condition is durably re-proven. The tests above stop at
# ``CandidateEmitter`` with ``FakeDeliverer`` and never reach
# ``CodexMerger.register_wake``/``ReviewService`` settlement at all; these
# compose the REAL ``CodexMerger`` and ``ReviewService`` -- reusing
# ``tests.integration.test_codex_merge_acceptance.Acceptance``, the same
# full local merge-flow harness ``tests/test_reviews.py`` already reuses
# rather than re-building its own composition.


def _infra_347_manifest(
    *, root, event_id: str, candidate_sha: str, branch: str
):
    from hermes_orchestrator.manifests import MANIFEST_VERSION, CandidateManifest
    from tests.integration.test_codex_merge_acceptance import BASE as _BASE
    from tests.integration.test_codex_merge_acceptance import NOW as _NOW

    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha=_BASE,
        branch=branch,
        linear_issues=("INFRA-347",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=_NOW.isoformat(),
    )


def _write_fresh_event(harness, *, event_id: str, candidate_sha: str, branch: str):
    from hermes_orchestrator.manifests import (
        read_manifest_snapshot,
        wake_event_for,
        write_manifest,
    )

    manifest = _infra_347_manifest(
        root=harness.root,
        event_id=event_id,
        candidate_sha=candidate_sha,
        branch=branch,
    )
    path = write_manifest(harness.root, manifest, head_sha=candidate_sha)
    snapshot = read_manifest_snapshot(path, root=harness.root)
    event = wake_event_for(manifest, path)
    return event, snapshot


@pytest.mark.asyncio
async def test_administrative_fresh_attempt_recovers_the_infra_347_shape(
    tmp_path: Path,
) -> None:
    """Reproduce the live INFRA-347 shape end to end (Sol correction
    e64b01cc, required test 1): a completed wake plus a
    corrections_required review for candidate A from an administrative
    missing-pull-request condition; after an exact matching pull
    request is durably re-proven, a fresh event for the unchanged
    candidate A is claimed, delivered, approved, and settled once,
    while the original review/correction history stays intact."""

    import json as _json

    from hermes_orchestrator.codex_merger import (
        MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,
        CodexMerger,
        github_administrative_reproof,
    )
    from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict
    from tests.integration.test_codex_merge_acceptance import (
        NOW,
        PROJECTS,
        REPOSITORY,
        Acceptance,
    )
    from tests.test_review_intake import NullRpc

    ISSUE = "INFRA-347"
    CANDIDATE = ("42722c586891" * 4)[:40]
    BRANCH = f"feature/{ISSUE.lower()}"
    PR_NUMBER = 265

    harness = Acceptance(tmp_path)
    try:
        original_event, _branch, pr_number = harness.prepare(
            ISSUE, CANDIDATE, pr_number=PR_NUMBER
        )
        assert _branch == BRANCH
        admitted = harness.admission.admit(
            "demo", original_event, received_generation=1
        )
        binding = VerdictBinding(
            repository=REPOSITORY, branch=BRANCH, reviewed_sha=CANDIDATE
        )
        administrative_document = {
            "verdict": "corrections_required",
            "repository": REPOSITORY,
            "branch": BRANCH,
            "reviewed_sha": CANDIDATE,
            "administrative_condition": "missing_pull_request",
            "packets": [
                {
                    "severity": "Important",
                    "repository": REPOSITORY,
                    "branch": BRANCH,
                    "reviewed_sha": CANDIDATE,
                    "evidence": "no open pull request was discovered at "
                    "the reviewed head",
                    "acceptance_criterion": "an exact pull request exists "
                    "before settlement",
                    "required_correction": "open the pull request at the "
                    "reviewed head",
                    "required_tests": ["test_pull_request_is_discovered"],
                }
            ],
        }
        administrative_verdict = parse_verdict(
            _json.dumps(administrative_document), expected=binding
        ).with_pr_number(pr_number)

        first = await harness.service.complete_review(
            admitted, ISSUE, administrative_verdict
        )
        assert first.state == "corrections_required"
        assert harness.merger.complete_admitted_wake(
            "demo", original_event.event_id
        )
        await harness.service.resume_settlements("demo")

        original_review_id = f"review:demo:{original_event.event_id}"
        original_row = harness.database.execute(
            "SELECT state, reason FROM reviews WHERE review_id = ?",
            (original_review_id,),
        ).fetchone()
        assert original_row["state"] == "corrections_required"
        assert original_row["reason"] == (
            "administrative_condition:missing_pull_request"
        )
        assert harness.claude.last_packet.reviewed_sha == CANDIDATE
        original_correction_count = len(harness.claude.deliveries)

        wake_row = harness.database.execute(
            "SELECT state FROM wake_deliveries WHERE project_key = 'demo' "
            "AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()
        assert wake_row["state"] == "completed"

        # --- the repaired condition: an exact open pull request at the
        # candidate's head, proven live through the SAME FakeGitHub the
        # harness's own GitHubIntakeGate already reads (``harness.github``
        # is exactly what ``prepare()`` staged: an open PR at head =
        # CANDIDATE, base = 'main'). A fresh ``CodexMerger`` (a simulated
        # restart/second process) is composed with
        # ``github_administrative_reproof`` wired over that identical
        # GitHub double, over the SAME durable database.
        recovering_merger = CodexMerger(
            rpc=NullRpc(),
            database=harness.database,
            projects=PROJECTS,
            prompt_file=Path(__file__).parent.parent
            / "prompts"
            / "codex-merger.md",
            now=lambda: NOW,
            administrative_reproof=github_administrative_reproof(
                projects=PROJECTS, github=harness.github,
                harness_opened=every_pull_request_harness_opened,
            ),
        )
        fresh_event, fresh_snapshot = _write_fresh_event(
            harness,
            event_id="fable_ready-infra-347-42722c586891-20260915T104524-retry",
            candidate_sha=CANDIDATE,
            branch=BRANCH,
        )

        registration = recovering_merger.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert registration.state == "pending"
        assert registration.claim_token is not None

        adopted_row = harness.database.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()
        assert adopted_row["event_id"] == fresh_event.event_id
        assert adopted_row["state"] == "claimed"

        journal_rows = harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ?",
            (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
        ).fetchall()
        assert len(journal_rows) == 1
        journal_payload = _json.loads(journal_rows[0]["payload_json"])
        assert journal_payload["candidate_sha"] == CANDIDATE
        assert journal_payload["issue_id"] == ISSUE
        assert journal_payload["prior_review_id"] == original_review_id
        assert journal_payload["administrative_condition"] == (
            "missing_pull_request"
        )

        # Idempotent: re-registering the SAME fresh event returns its
        # current state with no further adoption/journal write.
        again = recovering_merger.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert again.state == "in_flight"
        assert (
            harness.database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?",
                (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
            )
            == 1
        )

        assert recovering_merger.record_wake_delivery_success(
            "demo",
            thread_id=registration.thread_id,
            generation=registration.generation,
            event_id=fresh_event.event_id,
            claim_token=registration.claim_token,
            candidate_sha=CANDIDATE,
        )
        second_admitted = harness.admission.admit(
            "demo", fresh_event, received_generation=registration.generation
        )
        approved_document = {
            "verdict": "approved",
            "repository": REPOSITORY,
            "branch": BRANCH,
            "reviewed_sha": CANDIDATE,
            "packets": [],
        }
        approved_verdict = parse_verdict(
            _json.dumps(approved_document), expected=binding
        ).with_pr_number(pr_number)

        second = await harness.service.complete_review(
            second_admitted, ISSUE, approved_verdict
        )
        assert second.state == "merged"
        assert recovering_merger.complete_admitted_wake(
            "demo", fresh_event.event_id
        )

        # Settled exactly once: one merge call, one merged review row for
        # the fresh event.
        assert len(harness.github.merge_calls) == 1
        fresh_review_id = f"review:demo:{fresh_event.event_id}"
        fresh_row = harness.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (fresh_review_id,)
        ).fetchone()
        assert fresh_row["state"] == "merged"

        # The original review/correction history is untouched in
        # substance -- only superseded, exactly as an ordinary
        # corrections-required-then-approved cycle for the same issue
        # already behaves; nothing about it is rewritten or deleted.
        original_after = harness.database.execute(
            "SELECT state, reason FROM reviews WHERE review_id = ?",
            (original_review_id,),
        ).fetchone()
        assert original_after["state"] == "superseded"
        assert original_after["reason"] == (
            "administrative_condition:missing_pull_request"
        )
        assert len(harness.claude.deliveries) == original_correction_count
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_a_completed_substantive_review_never_reopens_without_changed_code(
    tmp_path: Path,
) -> None:
    """Sol correction e64b01cc, required test 2: a completed SUBSTANTIVE
    corrections_required review (no ``administrative_condition`` --
    Sol found a genuine defect) must not reopen on another same-sha
    event, no matter what an injected reproof port would say. Changed
    implementation evidence -- a genuinely different candidate sha --
    remains the only way past it."""

    from hermes_orchestrator.codex_merger import (
        MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,
        CodexMerger,
    )
    from tests.integration.test_codex_merge_acceptance import (
        NOW,
        PROJECTS,
        Acceptance,
    )
    from tests.test_review_intake import NullRpc

    ISSUE = "INFRA-347"
    CANDIDATE = ("42722c586891" * 4)[:40]
    BRANCH = f"feature/{ISSUE.lower()}"

    harness = Acceptance(tmp_path)
    try:
        first = await harness.submit(ISSUE, CANDIDATE, defect=True)
        assert first.state == "corrections_required"

        owner_before = harness.database.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()
        assert owner_before["state"] == "completed"
        original_event_id = str(owner_before["event_id"])

        original_review_id = f"review:demo:{original_event_id}"
        original_row = harness.database.execute(
            "SELECT reason FROM reviews WHERE review_id = ?",
            (original_review_id,),
        ).fetchone()
        # A genuine defect return carries no administrative marker at all.
        assert original_row["reason"] is None

        # A reproof port that ALWAYS says "yes" -- if a substantive
        # review were ever consulted through it, the bug would reopen
        # it anyway. This proves it is never even called: a genuine
        # defect review carries no typed administrative marker, so
        # ``_completed_administrative_review`` returns ``None`` before
        # any reproof port is ever reached.
        reproof_calls: list[tuple[str, object]] = []

        def always_true(project_key: str, candidate: object) -> bool:
            reproof_calls.append((project_key, candidate))
            return True

        recovering_merger = CodexMerger(
            rpc=NullRpc(),
            database=harness.database,
            projects=PROJECTS,
            prompt_file=Path(__file__).parent.parent
            / "prompts"
            / "codex-merger.md",
            now=lambda: NOW,
            administrative_reproof=always_true,
        )
        fresh_event, fresh_snapshot = _write_fresh_event(
            harness,
            event_id="fable_ready-infra-347-retry-no-admin",
            candidate_sha=CANDIDATE,
            branch=BRANCH,
        )

        registration = recovering_merger.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )

        assert registration.state == "completed"
        assert registration.claim_token is None
        owner_after = harness.database.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()
        assert owner_after["event_id"] == original_event_id
        assert owner_after["state"] == "completed"
        assert (
            harness.database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?",
                (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
            )
            == 0
        )
        assert reproof_calls == []
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_administrative_fresh_attempt_survives_interrupt_and_replay(
    tmp_path: Path,
) -> None:
    """Sol correction e64b01cc, required test 3: interrupt and replay the
    administrative fresh-attempt transition before and after delivery/
    submission -- a fresh :class:`CodexMerger` composed at each point
    (a simulated process restart over the same durable database) must
    see exactly one adoption, one delivery, one merge effect, with no
    duplicate journal and no conflicting verdict."""

    import json as _json

    from hermes_orchestrator.codex_merger import (
        MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,
        CodexMerger,
        github_administrative_reproof,
    )
    from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict
    from tests.integration.test_codex_merge_acceptance import (
        NOW,
        PROJECTS,
        REPOSITORY,
        Acceptance,
    )
    from tests.test_review_intake import NullRpc

    ISSUE = "INFRA-347"
    CANDIDATE = ("42722c586891" * 4)[:40]
    BRANCH = f"feature/{ISSUE.lower()}"
    PR_NUMBER = 265
    PROMPT_FILE = Path(__file__).parent.parent / "prompts" / "codex-merger.md"

    def _fresh_merger() -> Any:
        # A brand-new ``CodexMerger`` over the SAME durable database --
        # a simulated process restart, never reusing in-memory state
        # from a prior instance.
        return CodexMerger(
            rpc=NullRpc(),
            database=harness.database,
            projects=PROJECTS,
            prompt_file=PROMPT_FILE,
            now=lambda: NOW,
            administrative_reproof=github_administrative_reproof(
                projects=PROJECTS, github=harness.github,
                harness_opened=every_pull_request_harness_opened,
            ),
        )

    def _journal_count() -> int:
        return int(
            harness.database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?",
                (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
            )
        )

    def _owner_row() -> Any:
        return harness.database.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()

    def _owner_count() -> int:
        return int(
            harness.database.scalar(
                "SELECT count(*) FROM wake_deliveries WHERE project_key = "
                "'demo' AND candidate_sha = ?",
                (CANDIDATE,),
            )
        )

    harness = Acceptance(tmp_path)
    try:
        original_event, _branch, pr_number = harness.prepare(
            ISSUE, CANDIDATE, pr_number=PR_NUMBER
        )
        admitted = harness.admission.admit(
            "demo", original_event, received_generation=1
        )
        binding = VerdictBinding(
            repository=REPOSITORY, branch=BRANCH, reviewed_sha=CANDIDATE
        )
        administrative_document = {
            "verdict": "corrections_required",
            "repository": REPOSITORY,
            "branch": BRANCH,
            "reviewed_sha": CANDIDATE,
            "administrative_condition": "missing_pull_request",
            "packets": [
                {
                    "severity": "Important",
                    "repository": REPOSITORY,
                    "branch": BRANCH,
                    "reviewed_sha": CANDIDATE,
                    "evidence": "no open pull request was discovered at "
                    "the reviewed head",
                    "acceptance_criterion": "an exact pull request exists "
                    "before settlement",
                    "required_correction": "open the pull request at the "
                    "reviewed head",
                    "required_tests": ["test_pull_request_is_discovered"],
                }
            ],
        }
        administrative_verdict = parse_verdict(
            _json.dumps(administrative_document), expected=binding
        ).with_pr_number(pr_number)
        first = await harness.service.complete_review(
            admitted, ISSUE, administrative_verdict
        )
        assert first.state == "corrections_required"
        assert harness.merger.complete_admitted_wake(
            "demo", original_event.event_id
        )
        await harness.service.resume_settlements("demo")

        fresh_event, fresh_snapshot = _write_fresh_event(
            harness,
            event_id="fable_ready-infra-347-42722c586891-interrupt-replay",
            candidate_sha=CANDIDATE,
            branch=BRANCH,
        )

        # --- interrupt point 1: crash right after the adopt write, ------
        # before delivery. A restarted merger replaying the SAME fresh
        # event sees the claim already held -- no second adoption.
        merger_a = _fresh_merger()
        registration = merger_a.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert registration.state == "pending"
        assert registration.claim_token is not None
        assert _owner_row()["event_id"] == fresh_event.event_id
        assert _owner_count() == 1
        assert _journal_count() == 1

        merger_b = _fresh_merger()
        replay_before_delivery = merger_b.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert replay_before_delivery.state == "in_flight"
        assert replay_before_delivery.claim_token is None
        assert _owner_count() == 1
        assert _journal_count() == 1

        assert merger_b.record_wake_delivery_success(
            "demo",
            thread_id=registration.thread_id,
            generation=registration.generation,
            event_id=fresh_event.event_id,
            claim_token=registration.claim_token,
            candidate_sha=CANDIDATE,
        )

        # --- interrupt point 2: crash right after delivery, before ------
        # submission. A restarted merger replaying the SAME fresh event
        # sees it already delivered -- no re-adoption, no re-delivery.
        merger_c = _fresh_merger()
        replay_after_delivery = merger_c.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert replay_after_delivery.state == "delivered"
        assert replay_after_delivery.claim_token is None
        delivered_row = _owner_row()
        assert delivered_row["event_id"] == fresh_event.event_id
        assert delivered_row["state"] == "delivered"
        assert _owner_count() == 1
        assert _journal_count() == 1

        second_admitted = harness.admission.admit(
            "demo", fresh_event, received_generation=registration.generation
        )
        approved_document = {
            "verdict": "approved",
            "repository": REPOSITORY,
            "branch": BRANCH,
            "reviewed_sha": CANDIDATE,
            "packets": [],
        }
        approved_verdict = parse_verdict(
            _json.dumps(approved_document), expected=binding
        ).with_pr_number(pr_number)
        second = await harness.service.complete_review(
            second_admitted, ISSUE, approved_verdict
        )
        assert second.state == "merged"
        assert merger_c.complete_admitted_wake("demo", fresh_event.event_id)
        assert len(harness.github.merge_calls) == 1

        # --- interrupt point 3: crash right after settlement. A -----
        # restarted merger replaying the SAME fresh event finds it
        # completed with an approved (non-administrative) review -- no
        # duplicate merge effect, no duplicate journal.
        merger_d = _fresh_merger()
        replay_after_settlement = merger_d.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert replay_after_settlement.state == "completed"
        assert replay_after_settlement.claim_token is None
        settled_row = _owner_row()
        assert settled_row["event_id"] == fresh_event.event_id
        assert settled_row["state"] == "completed"
        assert _owner_count() == 1
        assert _journal_count() == 1
        assert len(harness.github.merge_calls) == 1

        fresh_review_id = f"review:demo:{fresh_event.event_id}"
        fresh_row = harness.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (fresh_review_id,)
        ).fetchone()
        assert fresh_row["state"] == "merged"
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_attested_administrative_condition_recovers_the_exact_legacy_shape(
    tmp_path: Path,
) -> None:
    """Sol correction 84e37f30, packet 1, required test 2: start from
    the EXACT legacy production shape -- a completed wake plus a
    ``corrections_required`` review whose ``reason`` is legacy ``NULL``
    (recorded before the typed ``administrative_condition`` marker
    existed at all). Proves it stays terminal with zero writes without
    explicit operator authority, applies the ONE supported bootstrap
    transition (``ReviewService.attest_administrative_condition``),
    then proves a fresh same-sha attempt re-proves the exact PR live
    and reaches normal claim/delivery/review/settlement exactly once --
    without rewriting the original review's prior history or its
    delivered correction."""

    import json as _json

    from hermes_orchestrator.codex_merger import (
        MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,
        CodexMerger,
        github_administrative_reproof,
    )
    from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict
    from tests.integration.test_codex_merge_acceptance import (
        NOW,
        PROJECTS,
        REPOSITORY,
        Acceptance,
    )
    from tests.test_review_intake import NullRpc

    ISSUE = "INFRA-347"
    CANDIDATE = ("42722c586891" * 4)[:40]
    BRANCH = f"feature/{ISSUE.lower()}"

    harness = Acceptance(tmp_path)
    try:
        first = await harness.submit(ISSUE, CANDIDATE, defect=True)
        assert first.state == "corrections_required"

        owner_before = harness.database.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()
        assert owner_before["state"] == "completed"
        original_event_id = str(owner_before["event_id"])
        original_review_id = f"review:demo:{original_event_id}"

        original_row = harness.database.execute(
            "SELECT state, reason FROM reviews WHERE review_id = ?",
            (original_review_id,),
        ).fetchone()
        assert original_row["state"] == "corrections_required"
        # The exact legacy shape this correction exists for: no typed
        # administrative marker at all, never inferred from the
        # correction's own prose.
        assert original_row["reason"] is None
        original_correction_count = len(harness.claude.deliveries)

        # --- Stays terminal without explicit authority: a fresh
        # same-sha event, registered BEFORE any attestation, finds no
        # typed marker to re-prove and never adopts -- exactly the
        # genuine-defect refusal, because ``_completed_administrative_
        # review`` never even decodes a typed condition from a legacy
        # NULL reason. The reproof port is never reached.
        pre_attest_event, pre_attest_snapshot = _write_fresh_event(
            harness,
            event_id="fable_ready-infra-347-42722c586891-pre-attest",
            candidate_sha=CANDIDATE,
            branch=BRANCH,
        )
        reproof_calls: list[tuple[str, object]] = []

        def always_true(project_key: str, candidate: object) -> bool:
            reproof_calls.append((project_key, candidate))
            return True

        pre_attest_merger = CodexMerger(
            rpc=NullRpc(),
            database=harness.database,
            projects=PROJECTS,
            prompt_file=Path(__file__).parent.parent
            / "prompts"
            / "codex-merger.md",
            now=lambda: NOW,
            administrative_reproof=always_true,
        )
        pre_registration = pre_attest_merger.register_wake(
            "demo", pre_attest_event, manifest=pre_attest_snapshot
        )
        assert pre_registration.state == "completed"
        assert pre_registration.claim_token is None
        assert reproof_calls == []
        owner_still = harness.database.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()
        assert owner_still["event_id"] == original_event_id
        assert owner_still["state"] == "completed"
        assert (
            harness.database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?",
                (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
            )
            == 0
        )

        # --- The ONE supported bootstrap/attestation transition.
        attested = harness.service.attest_administrative_condition(
            project_key="demo",
            issue_id=ISSUE,
            review_id=original_review_id,
            reviewed_sha=CANDIDATE,
            condition="missing_pull_request",
            reason=(
                "PR2/INFRA-347 recovery: administrative condition "
                "recorded before the typed marker existed"
            ),
        )
        assert attested.state == "corrections_required"
        assert attested.reason == "administrative_condition:missing_pull_request"
        # Nothing about the prior correction delivery is rewritten by
        # the attestation itself -- it is a marker attestation, never a
        # replay of the correction.
        assert len(harness.claude.deliveries) == original_correction_count

        # --- The live re-proof + fresh attempt: a fresh ``CodexMerger``
        # (a simulated restart) composed with ``github_administrative_
        # reproof`` wired over the SAME ``FakeGitHub`` ``prepare()``
        # already staged an exact open pull request on (open, head =
        # CANDIDATE, base = 'main', cleanly mergeable) -- the exact PR
        # this correction requires be re-proven live, never assumed.
        recovering_merger = CodexMerger(
            rpc=NullRpc(),
            database=harness.database,
            projects=PROJECTS,
            prompt_file=Path(__file__).parent.parent
            / "prompts"
            / "codex-merger.md",
            now=lambda: NOW,
            administrative_reproof=github_administrative_reproof(
                projects=PROJECTS, github=harness.github,
                harness_opened=every_pull_request_harness_opened,
            ),
        )
        fresh_event, fresh_snapshot = _write_fresh_event(
            harness,
            event_id="fable_ready-infra-347-42722c586891-retry",
            candidate_sha=CANDIDATE,
            branch=BRANCH,
        )

        registration = recovering_merger.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert registration.state == "pending"
        assert registration.claim_token is not None

        adopted_row = harness.database.execute(
            "SELECT event_id, state FROM wake_deliveries "
            "WHERE project_key = 'demo' AND candidate_sha = ?",
            (CANDIDATE,),
        ).fetchone()
        assert adopted_row["event_id"] == fresh_event.event_id
        assert adopted_row["state"] == "claimed"

        journal_rows = harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ?",
            (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
        ).fetchall()
        assert len(journal_rows) == 1
        journal_payload = _json.loads(journal_rows[0]["payload_json"])
        assert journal_payload["candidate_sha"] == CANDIDATE
        assert journal_payload["issue_id"] == ISSUE
        assert journal_payload["prior_review_id"] == original_review_id
        assert journal_payload["administrative_condition"] == (
            "missing_pull_request"
        )

        assert recovering_merger.record_wake_delivery_success(
            "demo",
            thread_id=registration.thread_id,
            generation=registration.generation,
            event_id=fresh_event.event_id,
            claim_token=registration.claim_token,
            candidate_sha=CANDIDATE,
        )
        second_admitted = harness.admission.admit(
            "demo", fresh_event, received_generation=registration.generation
        )
        binding = VerdictBinding(
            repository=REPOSITORY, branch=BRANCH, reviewed_sha=CANDIDATE
        )
        approved_document = {
            "verdict": "approved",
            "repository": REPOSITORY,
            "branch": BRANCH,
            "reviewed_sha": CANDIDATE,
            "packets": [],
        }
        approved_verdict = parse_verdict(
            _json.dumps(approved_document), expected=binding
        ).with_pr_number(14)

        second = await harness.service.complete_review(
            second_admitted, ISSUE, approved_verdict
        )
        assert second.state == "merged"
        assert recovering_merger.complete_admitted_wake(
            "demo", fresh_event.event_id
        )

        # Settled exactly once: one merge call, one merged review row
        # for the fresh event.
        assert len(harness.github.merge_calls) == 1
        fresh_review_id = f"review:demo:{fresh_event.event_id}"
        fresh_row = harness.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (fresh_review_id,)
        ).fetchone()
        assert fresh_row["state"] == "merged"

        # The original review's prior history is untouched in substance
        # -- only superseded, with the attested typed marker preserved
        # exactly, never rewritten -- and its delivered correction is
        # not replayed a second time.
        original_after = harness.database.execute(
            "SELECT state, reason FROM reviews WHERE review_id = ?",
            (original_review_id,),
        ).fetchone()
        assert original_after["state"] == "superseded"
        assert original_after["reason"] == (
            "administrative_condition:missing_pull_request"
        )
        assert len(harness.claude.deliveries) == original_correction_count

        # Replay is idempotent: re-registering the SAME fresh event
        # returns its current state with no further adoption/journal
        # write.
        again = recovering_merger.register_wake(
            "demo", fresh_event, manifest=fresh_snapshot
        )
        assert again.state == "completed"
        assert again.claim_token is None
        assert (
            harness.database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ?",
                (MERGER_FRESH_ATTEMPT_ADOPTED_EVENT,),
            )
            == 1
        )
    finally:
        harness.close()
