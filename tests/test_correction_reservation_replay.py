"""INFRA-358 correction 87a3de02 P1: replay of a corrected candidate.

``CandidateEmitter.emit`` forces the SAME replacement event id onto
every replay of one reserved corrected candidate (INFRA-358 correction
34ca2cd4 P1). A deferred or provenance-blocked intake returns from
``emit`` before the delivery await is ever reached, so a replay after
the prerequisite clears collides on its own immutable manifest with no
durable wake registered for it yet -- the exact shape the INFRA-219 L5
stale-manifest rule was built to refuse, mistaking this candidate's own
publication for a stranger's leftover file and leaving the reservation
permanently stuck.

The fix: when this candidate ALSO proved and reserved a binding, and
the on-disk manifest's own digest-sealed ``correction_binding`` is
byte-for-byte the SAME seven fields, the manifest can only be this
candidate's own (the reservation compare-and-set names at most one
candidate for this event id), so it is adopted with no durable wake
required. Every other manifest -- unbound, or bound to a different
correction or candidate -- still requires the durable wake row exactly
as before.

Review contract (the changed operation, "corrected-candidate emission
replay"):

* Entry point: ``candidate submit ISSUE --correction ID`` ->
  ``CandidateEmitter.emit`` (exercised here directly, composed exactly
  as ``merge_flow.build_merge_flow`` composes it -- fake git/deliverer/
  lease boundaries, real reservation/manifest/durable-wake/merger code).
* State change: manifest file reuse; no new durable row on a replay
  that adopts its own manifest.
* Identity: the 7-field ``correction_binding`` equality (correctionId,
  reviewedSha, payloadSha256, projectKey, issueId, branch,
  replacementCandidateSha) plus the existing candidate/base/branch/
  status identity check; the durable-wake requirement is UNCHANGED for
  every candidate that carries no binding of its own.
* Retry/recovery: replay converges on one manifest, one wake, one
  custody transfer, one correction retirement; a competing candidate is
  refused before any write.
* Refusal: ``EmissionBlocked`` (stale manifest / different identity) or
  ``CorrectionBindingRefused`` (``correction_binding_competing``), both
  zero-write.

Uses the real projection/transaction code (``lead_outbox.
prove_correction_binding`` / ``reserve_correction_binding_in``,
``CodexMerger.register_wake``) against real schema-shaped rows, via the
fixtures and helpers ``tests/test_execution_occupancy.py`` already
built for this same correction.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.ci_window import MergeWindowExhausted
from hermes_orchestrator.codex_queue import QueueDeliveryResult
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import CandidateEmitter, ResolvedLane
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_outbox import (
    CORRECTION_BINDING_COMPETING,
    CORRECTION_RESERVED_EVENT,
    CORRECTION_RESOLVED_EVENT,
    RESOLVED_CORRECTION_STATE,
    CorrectionBindingRefused,
    prove_correction_binding,
    reserve_correction_binding_in,
)
from hermes_orchestrator.manifests import read_manifest_snapshot
from hermes_orchestrator.merge_flow import DatabaseDurableWakeReader
from tests.test_emission import BASE, FakeDeliverer, FakeGitRunner
from tests.test_execution_occupancy import (  # noqa: F401  (pytest fixtures)
    ANCESTRY,
    PARENT_SHA,
    PROJECT,
    RACE_LOSER_SHA,
    RACE_WINNER_SHA,
    REPLACEMENT_SHA,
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
    start_builder_attempt,
)

ISSUE = "ENG-1"
BRANCH = "feature/eng-1"
NOW = datetime(2026, 9, 16, 3, 0, 0, tzinfo=UTC)


class _TogglingGate:
    """The exact ``IntakeGatePort`` shape a real CI/window owner
    presents: raises ``error`` until ``clear()``ed."""

    def __init__(self, error: Exception | None) -> None:
        self.error = error
        self.calls = 0

    def validate(self, project_key: str, candidate: object) -> None:
        del project_key, candidate
        self.calls += 1
        if self.error is not None:
            raise self.error

    def clear(self) -> None:
        self.error = None


class _FlakyDeliverer:
    """Delivers normally, except the FIRST call raises -- simulating a
    crash after the writer lease is already handed to sol but before
    delivery ever completes."""

    def __init__(self, *, fail_first: bool) -> None:
        self.events: list[tuple[str, Any]] = []
        self.calls = 0
        self._fail_first = fail_first

    async def deliver(self, project_key: str, event: Any) -> QueueDeliveryResult:
        self.calls += 1
        if self._fail_first and self.calls == 1:
            raise RuntimeError("simulated crash before delivery completed")
        self.events.append((project_key, event))
        return QueueDeliveryResult(
            delivered=True,
            attempts=1,
            thread_id="thr_demo",
            generation=1,
            reason="delivered",
        )


class _StatefulLeaseTransfer:
    """A worktree-lease writer fake that actually remembers its state
    across separate ``emit`` calls -- unlike a per-call fake, this lets
    a SECOND call's ``_hand_over_to_sol`` observe the FIRST call's
    completed transfer and correctly treat it as a no-op replay."""

    def __init__(self) -> None:
        self.writer_role = "fable"
        self.submitted_candidate_sha: str | None = None
        self.transfers: list[str] = []

    def get(self, lease_id: str) -> object:
        return SimpleNamespace(
            writer_role=self.writer_role,
            submitted_candidate_sha=self.submitted_candidate_sha,
        )

    def transfer_writer(self, lease_id: str, **kwargs: object) -> None:
        guard = kwargs.get("guard")
        if callable(guard):
            guard(None)
        self.writer_role = "sol"
        self.submitted_candidate_sha = kwargs.get("submitted_candidate_sha")
        self.transfers.append(str(kwargs.get("submitted_candidate_sha")))

    def prove_writer(self, lease_id: str, **kwargs: object) -> object:
        # INFRA-358 correction 07d8cd8b: the replay's locked custody
        # re-proof -- the guard runs, then this fake's own state must
        # still show the expected writer and candidate.
        guard = kwargs.get("guard")
        if callable(guard):
            guard(None)
        if (
            self.writer_role != kwargs.get("expected_writer_role")
            or self.submitted_candidate_sha
            != kwargs.get("submitted_candidate_sha")
        ):
            raise RuntimeError("custody no longer held")
        return self.get(lease_id)


def _fixture(database: Database, repo: Path) -> str:  # noqa: F811
    """One issue in review, holding an active correction reviewed at
    ``PARENT_SHA`` -- the exact shape
    ``TestTwoReplacementCandidatesRaceTheSameCorrection`` seeds."""

    seed_cell(database)
    seed_reviewer_channel(database)
    seed_issue(database, ISSUE, state="in_development")
    start_builder_attempt(database, ISSUE)
    hand_off_to_review(database, ISSUE)
    register_candidate_wake(
        database,
        repo,
        issue_id=ISSUE,
        candidate_sha=PARENT_SHA,
        event_id="evt-parent",
        prove=False,
    )
    return return_correction(database, ISSUE, reviewed_sha=PARENT_SHA)


def _make_emitter(
    database: Database,  # noqa: F811
    repo: Path,  # noqa: F811
    candidate_sha: str,
    *,
    intake_gate: Any | None = None,
    lease_transfer: Any | None = None,
    deliverer: Any | None = None,
    root: Path | None = None,
):
    """The real ``CandidateEmitter``, faked only at its external
    boundaries (git, the queue deliverer, the lease store) -- exactly
    the composition ``TestTwoReplacementCandidatesRaceTheSameCorrection.
    _emitter`` uses, extended with a wired ``durable_wake`` reader (the
    L5 port production actually binds, see
    ``merge_flow.DatabaseDurableWakeReader``) and an optional
    ``intake_gate`` so a deferred/blocked replay can be reproduced.
    """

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
    resolved_deliverer = deliverer if deliverer is not None else FakeDeliverer()
    resolved_lease_transfer = (
        lease_transfer if lease_transfer is not None else _StatefulLeaseTransfer()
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

    resolved_root = (
        root if root is not None else repo.parent / f"manifests-{candidate_sha[:8]}"
    )
    resolved_root.mkdir(parents=True, exist_ok=True)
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
        manifest_root=resolved_root,
        delivery=resolved_deliverer,
        now=lambda: NOW,
        intake_gate=intake_gate,
        lease_transfer=resolved_lease_transfer,
        correction_binding=prove,
        reserve_correction=reserve,
        durable_wake=DatabaseDurableWakeReader(database),
    )
    return emitter, resolved_root, resolved_deliverer, resolved_lease_transfer


def _lane(
    candidate_sha: str, repo: Path, *, lease_id: str = "lease-eng-1"  # noqa: F811
) -> ResolvedLane:
    return ResolvedLane(
        project_key=PROJECT,
        issue_id=ISSUE,
        lease_id=lease_id,
        path=repo,
        branch=BRANCH,
        expected_head=candidate_sha,
    )


def _register_via_merger(
    database: Database,  # noqa: F811
    repo: Path,  # noqa: F811
    manifest_path: Path,
    event: Any,
    root: Path,
):
    snapshot = read_manifest_snapshot(
        manifest_path, root=root, expected_digest=event.manifest_digest
    )
    merger = build_merger(database, repo)
    return merger.register_wake(PROJECT, event, manifest=snapshot)


def _reserved_event_count(database: Database) -> int:  # noqa: F811
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?",
            (CORRECTION_RESERVED_EVENT,),
        )
    )


def _resolved_event_count(database: Database) -> int:  # noqa: F811
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?",
            (CORRECTION_RESOLVED_EVENT,),
        )
    )


def _wake_count(database: Database) -> int:  # noqa: F811
    return int(database.scalar("SELECT COUNT(*) FROM wake_deliveries"))


class TestReplayConvergesAtEveryCrashBoundary:
    """Case 1: crash/replay at each documented boundary."""

    def test_a_after_reservation_only_no_manifest_replay_converges(
        self, database: Database, repo: Path  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        # ``_fixture`` already registered ONE durable wake -- the
        # ORIGINAL parent candidate's ("evt-parent") -- so every count
        # below is relative to this baseline, not zero.
        baseline_wakes = _wake_count(database)
        binding = prove_binding(
            database,
            issue_id=ISSUE,
            branch=BRANCH,
            candidate_sha=REPLACEMENT_SHA,
            correction_id=correction_id,
        )
        assert binding is not None
        with database.transaction() as connection:
            first = reserve_correction_binding_in(
                connection,
                EventStore(database),
                binding=binding,
                candidate_sha=REPLACEMENT_SHA,
                replacement_event_id="evt-replacement",
                now=NOW,
            )
        assert first.replayed is False
        assert _reserved_event_count(database) == 1
        assert _wake_count(database) == baseline_wakes

        # ... crash here, before any manifest. The replay runs the REAL
        # emitter end to end: it re-proves, re-reserves idempotently
        # (reusing "evt-replacement"), writes the FIRST manifest for
        # that event id, and delivers.
        emitter, root, _deliverer, _lease_transfer = _make_emitter(
            database, repo, REPLACEMENT_SHA
        )
        result = asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )
        assert result.reused_manifest is False
        assert result.delivery.delivered is True
        assert result.event.event_id == "evt-replacement"
        assert len(list(root.iterdir())) == 1
        assert _reserved_event_count(database) == 1

        registration = _register_via_merger(
            database, repo, result.manifest_path, result.event, root
        )
        # "queued" (not "claimed") is expected here: the ORIGINAL
        # parent candidate's wake still holds the one-candidate-at-a-time
        # reviewer slot in this fixture (nothing settled it) -- retirement
        # of the correction happens in the SAME transaction regardless of
        # which of the two this registration lands as.
        assert registration.state in ("claimed", "queued")
        assert _wake_count(database) == baseline_wakes + 1
        assert _resolved_event_count(database) == 1
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )

    def test_b_after_manifest_publication_with_deferred_intake_replay_converges(
        self, database: Database, repo: Path  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        # ``_fixture`` already registered ONE durable wake -- the
        # ORIGINAL parent candidate's -- so counts below are relative
        # to this baseline.
        baseline_wakes = _wake_count(database)
        gate = _TogglingGate(MergeWindowExhausted("full", unresolved=("m1",)))

        emitter, root, deliverer, lease_transfer = _make_emitter(
            database, repo, REPLACEMENT_SHA, intake_gate=gate
        )
        deferred = asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )
        assert deferred.intake == "deferred"
        assert deferred.delivery.delivered is False
        assert len(list(root.iterdir())) == 1
        assert _wake_count(database) == baseline_wakes
        assert _reserved_event_count(database) == 1
        assert lease_transfer.transfers == []
        assert deliverer.events == []

        # The window drains -- an ordinary, self-resolving wait -- and
        # the SAME candidate replays. A SEPARATE emitter instance (a
        # fresh process) hits the SAME manifest root (derived from the
        # SAME candidate sha) and the SAME reservation.
        gate.clear()
        emitter2, root2, deliverer2, lease_transfer2 = _make_emitter(
            database, repo, REPLACEMENT_SHA, intake_gate=gate
        )
        assert root2 == root
        replayed = asyncio.run(
            emitter2.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )
        assert replayed.reused_manifest is True
        assert replayed.delivery.delivered is True
        assert replayed.event.event_id == deferred.event.event_id
        assert len(list(root.iterdir())) == 1
        assert _reserved_event_count(database) == 1
        assert lease_transfer2.transfers == [REPLACEMENT_SHA]
        assert len(deliverer2.events) == 1

        registration = _register_via_merger(
            database, repo, replayed.manifest_path, replayed.event, root
        )
        assert registration.state in ("claimed", "queued")
        assert _wake_count(database) == baseline_wakes + 1
        assert _resolved_event_count(database) == 1
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )

    # Case 1.c (crash during provenance capture / blocked provenance) is
    # NOT covered by a separate test: composing the emitter with a
    # ``RolePackageStore`` that blocks exactly once would duplicate the
    # existing ``RolePackageStore``/``ProvenanceBlocker`` fakes in
    # ``tests/test_emission.py`` for no additional coverage here --
    # ``_provenance_blocker`` returning non-``None`` makes ``emit``
    # return EARLY in EXACTLY the same shape as the deferred-intake
    # return in case 1.b above (manifest already written, durable wake
    # never registered, ``EmissionResult.intake ==
    # "blocked_provenance"`` instead of ``"deferred"``), and the reuse
    # branch's ``own_reserved_manifest`` check does not distinguish
    # between the two reasons emit returned early. Case 1.b already
    # proves that shape replays and converges.

    def test_d_after_lease_transfer_but_before_delivery_replay_is_a_no_op_transfer(
        self, database: Database, repo: Path  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        baseline_wakes = _wake_count(database)
        lease_transfer = _StatefulLeaseTransfer()

        emitter, root, _deliverer, _lt = _make_emitter(
            database,
            repo,
            REPLACEMENT_SHA,
            lease_transfer=lease_transfer,
            deliverer=_FlakyDeliverer(fail_first=True),
        )
        with pytest.raises(RuntimeError, match="simulated crash"):
            asyncio.run(
                emitter.emit(
                    PROJECT,
                    ISSUE,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=_lane(REPLACEMENT_SHA, repo),
                )
            )
        assert lease_transfer.transfers == [REPLACEMENT_SHA]
        assert len(list(root.iterdir())) == 1
        assert _wake_count(database) == baseline_wakes
        assert _reserved_event_count(database) == 1

        # ... crash here: the lease is already sol's, nothing was ever
        # delivered. The replay's OWN ``_hand_over_to_sol`` observes the
        # SAME stateful lease (sol, this exact candidate sha already
        # recorded) and must treat it as a no-op -- no second transfer.
        emitter2, root2, _deliverer2, _lt2 = _make_emitter(
            database,
            repo,
            REPLACEMENT_SHA,
            lease_transfer=lease_transfer,
            deliverer=_FlakyDeliverer(fail_first=False),
        )
        replayed = asyncio.run(
            emitter2.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )
        assert replayed.delivery.delivered is True
        assert replayed.reused_manifest is True
        # Unchanged: no second transfer.
        assert lease_transfer.transfers == [REPLACEMENT_SHA]
        assert len(list(root.iterdir())) == 1

        registration = _register_via_merger(
            database, repo, replayed.manifest_path, replayed.event, root2
        )
        assert registration.state in ("claimed", "queued")
        assert _wake_count(database) == baseline_wakes + 1
        assert _resolved_event_count(database) == 1

    def test_e_after_wake_registration_replay_writes_nothing_new(
        self, database: Database, repo: Path  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        baseline_wakes = _wake_count(database)
        emitter, root, _deliverer, lease_transfer = _make_emitter(
            database, repo, REPLACEMENT_SHA
        )
        result = asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )
        assert result.delivery.delivered is True
        registration = _register_via_merger(
            database, repo, result.manifest_path, result.event, root
        )
        assert registration.state in ("claimed", "queued")
        assert _wake_count(database) == baseline_wakes + 1
        assert _resolved_event_count(database) == 1
        assert _reserved_event_count(database) == 1
        manifests_before = sorted(root.iterdir())
        transfers_before = list(lease_transfer.transfers)
        wakes_before = _wake_count(database)

        # Replaying registration (the SAME event, already registered) and
        # re-emitting (the SAME candidate, already retired) must write
        # nothing new at the durable level.
        _register_via_merger(database, repo, result.manifest_path, result.event, root)
        replay_result = asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )
        assert replay_result.reused_manifest is True
        assert replay_result.event.event_id == result.event.event_id
        assert sorted(root.iterdir()) == manifests_before
        assert lease_transfer.transfers == transfers_before
        assert _wake_count(database) == wakes_before
        assert _reserved_event_count(database) == 1
        assert _resolved_event_count(database) == 1
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )


class TestTwoRealConnectionsRaceTheSameCorrection:
    """Case 2: two genuine SQLite connections, not two sequential calls
    on one handle -- ``threading.Barrier`` releases both right before
    ``emitter.emit`` so they contend for the real ``BEGIN IMMEDIATE``
    reservation CAS. Each thread opens its OWN ``Database.open`` handle
    on the SAME file from INSIDE the thread (SQLite's same-thread guard
    stays on -- see ``Database.open``'s own comment -- so a handle can
    never be shared across threads; this mirrors
    ``TestOneAuthoritativeEffectiveLimit.
    test_two_connections_race_the_last_configured_slot`` exactly).
    """

    def test_exactly_one_publishes_the_loser_is_refused_competing_with_zero_writes(
        self, database: Database, repo: Path, tmp_path: Path  # noqa: F811
    ) -> None:
        correction_id = _fixture(database, repo)
        baseline_wakes = _wake_count(database)
        for sha in (RACE_WINNER_SHA, RACE_LOSER_SHA):
            assert (
                prove_binding(
                    database,
                    issue_id=ISSUE,
                    branch=BRANCH,
                    candidate_sha=sha,
                    correction_id=correction_id,
                    ancestors={PARENT_SHA: {RACE_WINNER_SHA, RACE_LOSER_SHA}},
                )
                is not None
            )

        path = tmp_path / "state.db"
        root = repo.parent / "manifests-race"
        root.mkdir(parents=True, exist_ok=True)
        barrier = threading.Barrier(2)
        outcomes: dict[str, tuple[str, Any, Any, Any]] = {}

        def run(sha: str) -> None:
            # A SQLite connection belongs to the thread that opened it
            # (``Database.open``'s own same-thread guard), so each
            # racer opens its OWN handle on the same file, exactly as
            # ``test_two_connections_race_the_last_configured_slot``
            # does.
            handle = Database.open(path)
            try:
                emitter, _root, deliverer, lease_transfer = _make_emitter(
                    handle, repo, sha, root=root
                )
                barrier.wait(timeout=30)
                try:
                    result = asyncio.run(
                        emitter.emit(
                            PROJECT,
                            ISSUE,
                            verification=(("uv run pytest -q", "1 passed"),),
                            correction_id=correction_id,
                            resolved_lane=_lane(sha, repo, lease_id=f"lease-{sha[:4]}"),
                        )
                    )
                    outcomes[sha] = ("published", result, deliverer, lease_transfer)
                except Exception as error:
                    outcomes[sha] = ("refused", error, deliverer, lease_transfer)
            finally:
                handle.close()

        threads = [
            threading.Thread(target=run, args=(sha,))
            for sha in (RACE_WINNER_SHA, RACE_LOSER_SHA)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert set(outcomes) == {RACE_WINNER_SHA, RACE_LOSER_SHA}
        winners = [sha for sha, value in outcomes.items() if value[0] == "published"]
        losers = [sha for sha, value in outcomes.items() if value[0] == "refused"]
        assert len(winners) == 1 and len(losers) == 1, outcomes

        _kind, error, loser_deliverer, loser_transfer = outcomes[losers[0]]
        assert isinstance(error, CorrectionBindingRefused), (
            f"expected a typed competing refusal, got "
            f"{type(error).__name__}: {error}"
        )
        assert error.code == CORRECTION_BINDING_COMPETING
        assert loser_deliverer.events == []
        assert loser_transfer.transfers == []

        _kind, result, win_deliverer, win_transfer = outcomes[winners[0]]
        assert result.delivery.delivered is True
        assert len(win_deliverer.events) == 1
        assert win_transfer.transfers == [winners[0]]
        # ONE shared manifest root: exactly one file total, the winner's.
        assert len(list(root.iterdir())) == 1
        assert _reserved_event_count(database) == 1

        registration = _register_via_merger(
            database, repo, result.manifest_path, result.event, root
        )
        assert registration.state in ("claimed", "queued")
        assert _wake_count(database) == baseline_wakes + 1
        assert _resolved_event_count(database) == 1
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )


class TestCorrectionResubmissionWhileThePullRequestSlotIsOccupied:
    """INFRA-404: a ``--correction`` resubmission made while another pull
    request holds the one open slot is REGISTERED, not refused -- and its
    binding is reserved at registration, never deferred to publication.
    """

    def test_the_binding_is_reserved_and_retired_at_registration(
        self, database: Database, repo: Path  # noqa: F811
    ) -> None:
        from hermes_orchestrator.review_intake import OpenPullRequestOccupied

        correction_id = _fixture(database, repo)
        baseline_wakes = _wake_count(database)
        gate = _TogglingGate(
            OpenPullRequestOccupied(
                "the open pull request branch does not match the candidate",
                pr_number=316,
            )
        )
        emitter, root, deliverer, lease_transfer = _make_emitter(
            database, repo, REPLACEMENT_SHA, intake_gate=gate
        )

        queued = asyncio.run(
            emitter.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )

        # Exactly what an unblocked submission does: one manifest, the
        # reservation, the custody hand-over, the delivery -- under the
        # typed queued outcome naming the occupying pull request.
        assert queued.intake == "queued_open_pull_request"
        assert queued.intake_pr_number == 316
        assert len(list(root.iterdir())) == 1
        assert _reserved_event_count(database) == 1
        assert lease_transfer.transfers == [REPLACEMENT_SHA]
        assert len(deliverer.events) == 1

        registration = _register_via_merger(
            database, repo, queued.manifest_path, queued.event, root
        )
        assert registration.state in ("claimed", "queued")
        assert _wake_count(database) == baseline_wakes + 1
        assert _resolved_event_count(database) == 1
        assert (
            database.scalar(
                "SELECT state FROM lead_corrections WHERE correction_id = ?",
                (correction_id,),
            )
            == RESOLVED_CORRECTION_STATE
        )

        # Replay of the identical submit while still occupied: same event,
        # same manifest, no second reservation, no second wake.
        emitter2, root2, _deliverer2, _transfer2 = _make_emitter(
            database, repo, REPLACEMENT_SHA, intake_gate=gate
        )
        replayed = asyncio.run(
            emitter2.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(REPLACEMENT_SHA, repo),
            )
        )
        assert replayed.intake == "queued_open_pull_request"
        assert replayed.event.event_id == queued.event.event_id
        assert replayed.reused_manifest is True
        assert len(list(root2.iterdir())) == 1
        assert _reserved_event_count(database) == 1
        replay_registration = _register_via_merger(
            database, repo, replayed.manifest_path, replayed.event, root2
        )
        assert replay_registration.state != "conflict"
        assert _wake_count(database) == baseline_wakes + 1
        assert _resolved_event_count(database) == 1

    def test_a_competing_sha_is_still_refused_while_occupied(
        self, database: Database, repo: Path  # noqa: F811
    ) -> None:
        """``correction_binding_competing`` keeps its semantics: the
        reserved sha holds the correction while it waits for the slot; a
        different sha is refused typed, before its own manifest, custody
        transfer or delivery."""

        from hermes_orchestrator.review_intake import OpenPullRequestOccupied

        correction_id = _fixture(database, repo)
        gate = _TogglingGate(OpenPullRequestOccupied("occupied", pr_number=316))
        root = repo.parent / "manifests-occupied-race"
        winner, _root, _deliverer, _transfer = _make_emitter(
            database, repo, RACE_WINNER_SHA, intake_gate=gate, root=root
        )
        first = asyncio.run(
            winner.emit(
                PROJECT,
                ISSUE,
                verification=(("uv run pytest -q", "1 passed"),),
                correction_id=correction_id,
                resolved_lane=_lane(RACE_WINNER_SHA, repo),
            )
        )
        assert first.intake == "queued_open_pull_request"

        loser, _root, loser_deliverer, loser_transfer = _make_emitter(
            database, repo, RACE_LOSER_SHA, intake_gate=gate, root=root
        )
        with pytest.raises(CorrectionBindingRefused) as refused:
            asyncio.run(
                loser.emit(
                    PROJECT,
                    ISSUE,
                    verification=(("uv run pytest -q", "1 passed"),),
                    correction_id=correction_id,
                    resolved_lane=_lane(RACE_LOSER_SHA, repo, lease_id="lease-loser"),
                )
            )
        assert refused.value.code == CORRECTION_BINDING_COMPETING
        assert loser_deliverer.events == []
        assert loser_transfer.transfers == []
        assert len(list(root.iterdir())) == 1
