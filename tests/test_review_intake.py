"""Verify one-candidate wake admission for the Merger review boundary."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import (
    MERGER_MODEL,
    MERGER_PROVIDER,
    CodexMerger,
    ReviewerChannel,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    WakeEvent,
    manifest_digest_for,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeamService,
)
from hermes_orchestrator.review_drift import DriftVerdict
from hermes_orchestrator.review_intake import (
    AdmittedCandidate,
    BranchHeadUnknown,
    CandidateAdmission,
    CandidateRejected,
    CompositeIntakeGate,
    StackBaseUnproven,
    TerminalParentGate,
)

HEAD = "1" * 40
BASE = "2" * 40


class NullRpc:
    """The merger's RPC surface, restricted to exactly the calls
    ``CodexMerger.configure_adopted_thread`` makes to prove an adopted
    replacement thread's identity (INFRA-303 Sol correction 0bbc3600,
    C05); admission itself must still never reach any other call, so
    anything else still raises."""

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        if method == "thread/read":
            # Mirrors tests.test_codex_merger.FakeRpc's default: a
            # well-behaved persisted thread reports its OWN identity
            # matching whatever was requested of it. No runtime
            # ``status`` is invented.
            thread_id = (params or {}).get("threadId")
            return {
                "thread": {
                    "id": thread_id,
                    "model": MERGER_MODEL,
                    "modelProvider": MERGER_PROVIDER,
                }
            }
        if method == "threadSection/list":
            return {"data": [{"id": "sec_pinned", "name": "Pinned"}]}
        if method in ("thread/name/set", "thread/section/move", "thread/goal/set"):
            return {}
        raise AssertionError("admission must not use the RPC surface")


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def merger(database: Database) -> CodexMerger:
    prompt = Path(__file__).parent.parent / "prompts" / "codex-merger.md"
    return CodexMerger(
        rpc=NullRpc(),
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        prompt_file=prompt,
        now=lambda: datetime(2026, 8, 28, tzinfo=UTC),
    )


def stored_channel(database: Database, generation: int = 1) -> None:
    """Seed a ``ready`` reviewer channel with the one proven Sol
    identity (model/provider/model_verified_at) already persisted --
    INFRA-187 correction a63d6197 requires ``ProjectTeamService.bind_sol``
    to verify the persisted model/provider before a pair may bind, so
    every test whose pair must actually reach ``ready`` (via
    ``ready_team`` below) needs that proof on the row, not just the
    thread/generation key."""

    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, model, provider, "
            "model_verified_at, created_at, updated_at"
            ") VALUES ('demo', 'thr_stored', ?, 'ready', ?, ?, ?, ?, ?)",
            (
                generation,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
                stamp,
                stamp,
                stamp,
            ),
        )


def manifest() -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-1",
        status="FABLE_READY",
        candidate_sha=HEAD,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )


def registered_event(
    merger: CodexMerger,
    tmp_path: Path,
    event_id: str = "evt-1",
    candidate_sha: str = HEAD,
) -> tuple[WakeEvent, Any]:
    """Write the immutable manifest and durably register its wake."""

    document = manifest()
    if event_id != "evt-1" or candidate_sha != HEAD:
        document = CandidateManifest(
            manifest_version=document.manifest_version,
            event_id=event_id,
            status=document.status,
            candidate_sha=candidate_sha,
            base_sha=document.base_sha,
            branch=document.branch,
            linear_issues=document.linear_issues,
            changed_files=document.changed_files,
            verification=document.verification,
            blockers=document.blockers,
            created_at=document.created_at,
        )
    path = write_manifest(tmp_path, document, head_sha=candidate_sha)
    snapshot = read_manifest_snapshot(path, root=tmp_path)
    event = wake_event_for(document, path)
    return event, merger.register_wake("demo", event, manifest=snapshot)


def delivered_event(
    merger: CodexMerger,
    tmp_path: Path,
    event_id: str = "evt-1",
    candidate_sha: str = HEAD,
) -> WakeEvent:
    event, registration = registered_event(
        merger, tmp_path, event_id, candidate_sha
    )
    assert registration.state == "pending"
    assert registration.claim_token is not None
    assert registration.thread_id is not None
    assert registration.generation is not None
    assert merger.record_wake_delivery_success(
        "demo",
        thread_id=registration.thread_id,
        generation=registration.generation,
        event_id=event.event_id,
        claim_token=registration.claim_token,
        candidate_sha=event.candidate_sha,
    ) is True
    return event


class PassingGate:
    def validate(self, project_key: str, candidate: CandidateManifest) -> None:
        return None


def admission(
    merger: CodexMerger,
    tmp_path: Path,
    head: str = HEAD,
    base_ok: bool = True,
    intake_gate: Any = None,
    teams: ProjectTeamService | None = None,
) -> CandidateAdmission:
    return CandidateAdmission(
        channels=merger,
        manifest_root=tmp_path,
        branch_head=lambda project_key, branch: head,
        base_policy=lambda project_key, base_sha: base_ok,
        intake_gate=intake_gate if intake_gate is not None else PassingGate(),
        teams=teams,
    )


def seed_fable_cell(
    database: Database,
    *,
    cell_id: str = "cell-1",
    project_key: str = "demo",
    state: str = "active",
) -> None:
    stamp = datetime(2026, 8, 28, tzinfo=UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at, lane_role) "
            "VALUES (?, ?, ?, 'max-c', 'sess-fable-1', ?, ?, 'development')",
            (cell_id, project_key, state, stamp, stamp),
        )


def ready_team(
    database: Database,
    *,
    project_key: str = "demo",
    cell_id: str = "cell-1",
    thread_id: str = "thr_stored",
    sol_generation: int = 1,
) -> ProjectTeamService:
    """A durable ready pair bound to the given Fable cell + Sol channel.

    Assumes the caller already seeded both the ``project_cells`` row
    (``seed_fable_cell``) and the ``reviewer_channels`` row
    (``stored_channel``) it references.
    """

    teams = ProjectTeamService(database)
    team = teams.reserve(
        project_key, repo_path="/repo/demo", integration_branch="main"
    )
    team = teams.bind_fable(
        project_key,
        expected_generation=team.generation,
        cell_id=cell_id,
        session_id="sess-fable-1",
        profile_alias="max-c",
    )
    teams.bind_sol(
        project_key,
        expected_generation=team.generation,
        thread_id=thread_id,
        sol_generation=sol_generation,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    return teams


def test_admits_exactly_one_validated_candidate(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    admitted = admission(merger, tmp_path).admit("demo", event, received_generation=1)

    assert isinstance(admitted, AdmittedCandidate)
    assert admitted.manifest == manifest()
    assert admitted.thread_id == "thr_stored"
    assert admitted.generation == 1
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "admitted"

    with pytest.raises(CandidateRejected, match="one"):
        admission(merger, tmp_path).admit("demo", event, received_generation=1)


def test_rejects_a_stale_generation_without_state_change(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database, generation=3)
    event = delivered_event(merger, tmp_path)

    with pytest.raises(CandidateRejected, match="generation"):
        admission(merger, tmp_path).admit("demo", event, received_generation=1)

    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_rejects_wake_and_manifest_disagreement(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    delivered_event(merger, tmp_path)
    mismatched = WakeEvent(
        status="FABLE_READY",
        issue_id="ENG-9",
        candidate_sha="3" * 40,
        base_sha=BASE,
        manifest_path=str(tmp_path / "evt-1.json"),
        event_id="evt-1",
        manifest_digest=manifest_digest_for(manifest()),
    )

    with pytest.raises(CandidateRejected, match="manifest"):
        admission(merger, tmp_path).admit("demo", mismatched, received_generation=1)

    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_rejects_a_candidate_that_is_not_the_branch_head(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    with pytest.raises(CandidateRejected, match="head"):
        admission(merger, tmp_path, head="4" * 40).admit(
            "demo", event, received_generation=1
        )
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_rejects_a_stale_base_by_policy(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    with pytest.raises(CandidateRejected, match="base"):
        admission(merger, tmp_path, base_ok=False).admit(
            "demo", event, received_generation=1
        )


def test_rejects_a_mutable_manifest(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    (tmp_path / "evt-1.json").chmod(0o644)

    with pytest.raises(CandidateRejected, match="mutable"):
        admission(merger, tmp_path).admit("demo", event, received_generation=1)


def test_admission_requires_base_policy_and_intake_gate(
    merger: CodexMerger, tmp_path: Path
) -> None:
    with pytest.raises(TypeError):
        CandidateAdmission(  # type: ignore[call-arg]
            channels=merger,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: HEAD,
        )
    with pytest.raises(ValueError, match="base policy"):
        CandidateAdmission(
            channels=merger,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: HEAD,
            base_policy=None,  # type: ignore[arg-type]
            intake_gate=PassingGate(),
        )
    with pytest.raises(ValueError, match="intake gate"):
        CandidateAdmission(
            channels=merger,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: HEAD,
            base_policy=lambda project_key, base_sha: True,
            intake_gate=None,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="intake gate"):
        CandidateAdmission(
            channels=merger,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: HEAD,
            base_policy=lambda project_key, base_sha: True,
            intake_gate=object(),  # type: ignore[arg-type]
        )


def test_validators_run_in_order_before_the_admission_cas(
    merger: CodexMerger,
    database: Database,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    order: list[str] = []

    class RecordingGate:
        def validate(
            self, project_key: str, candidate: CandidateManifest
        ) -> None:
            order.append("gate")

    def recording_policy(project_key: str, base_sha: str) -> bool:
        order.append("base_policy")
        return True

    real_admit = merger.admit_wake

    def recording_admit(*args: Any, **kwargs: Any) -> bool:
        order.append("admit_cas")
        return real_admit(*args, **kwargs)

    monkeypatch.setattr(merger, "admit_wake", recording_admit)

    gate = CandidateAdmission(
        channels=merger,
        manifest_root=tmp_path,
        branch_head=lambda project_key, branch: HEAD,
        base_policy=recording_policy,
        intake_gate=RecordingGate(),
    )
    gate.admit("demo", event, received_generation=1)

    assert order == ["base_policy", "gate", "admit_cas"]


def test_rejects_manifests_outside_the_configured_root(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    root = tmp_path / "root"
    root.mkdir()
    event = delivered_event(merger, tmp_path)

    with pytest.raises(CandidateRejected, match="root"):
        admission(merger, root).admit("demo", event, received_generation=1)


def test_intake_gate_runs_before_admission_and_fails_closed(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    seen: list[tuple[str, str]] = []

    class RejectingGate:
        def validate(
            self, project_key: str, candidate: CandidateManifest
        ) -> None:
            seen.append((project_key, candidate.event_id))
            raise CandidateRejected(
                "previous pull request CI is unreconciled"
            )

    with pytest.raises(CandidateRejected, match="unreconciled"):
        admission(merger, tmp_path, intake_gate=RejectingGate()).admit(
            "demo", event, received_generation=1
        )

    assert seen == [("demo", "evt-1")]
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_replacement_during_admission_never_admits_the_old_thread(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    class ReplacingGate:
        def validate(
            self, project_key: str, candidate: CandidateManifest
        ) -> None:
            merger.begin_replacement(
                "demo",
                expected_thread_id="thr_stored",
                expected_generation=1,
                reason="thread lost",
            )
            merger.complete_replacement(
                "demo",
                expected_thread_id="thr_stored",
                expected_generation=1,
                new_thread_id="thr_new",
            )

    with pytest.raises(CandidateRejected, match="one"):
        admission(merger, tmp_path, intake_gate=ReplacingGate()).admit(
            "demo", event, received_generation=1
        )

    row = database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    )
    assert row == "delivered"


def test_concurrent_candidates_cannot_both_be_admitted(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    first = delivered_event(merger, tmp_path)
    # INFRA-221 keeps a second candidate durably QUEUED behind the first,
    # so two delivered rows can no longer arise through registration.
    # ``admit_wake``'s single-admitted compare-and-swap is an independent
    # durable defense that must still hold, so force exactly the
    # two-delivered shape a database written before that gate can carry.
    second, registration = registered_event(
        merger, tmp_path, event_id="evt-2", candidate_sha="5" * 40
    )
    assert registration.state == "queued"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'delivered', "
            "thread_id = 'thr_stored', generation = 1 WHERE event_id = 'evt-2'"
        )

    admitted = admission(merger, tmp_path).admit(
        "demo", first, received_generation=1
    )
    assert admitted.manifest.event_id == "evt-1"

    gate = admission(merger, tmp_path, head="5" * 40)
    with pytest.raises(CandidateRejected, match="one"):
        gate.admit("demo", second, received_generation=1)

    assert merger.complete_admitted_wake("demo", "evt-1") is True
    released = gate.admit("demo", second, received_generation=1)
    assert released.manifest.event_id == "evt-2"


def test_admission_cannot_transition_a_divergent_delivered_row(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    delivered_event(merger, tmp_path)

    path = tmp_path / "evt-1.json"
    os.chmod(path, 0o644)
    path.unlink()
    replacement = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-1",
        status="FABLE_READY",
        candidate_sha="3" * 40,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )
    write_manifest(tmp_path, replacement, head_sha="3" * 40)
    forged = wake_event_for(replacement, path)

    with pytest.raises(CandidateRejected, match="one"):
        admission(merger, tmp_path, head="3" * 40).admit(
            "demo", forged, received_generation=1
        )

    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"
    assert database.scalar(
        "SELECT candidate_sha FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == HEAD


def test_stale_generation_delivery_cannot_be_admitted_as_new(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    merger.begin_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        reason="thread lost",
    )
    merger.complete_replacement(
        "demo",
        expected_thread_id="thr_stored",
        expected_generation=1,
        new_thread_id="thr_new",
    )
    # ``admit`` refuses immediately with "... is not ready" (never
    # reaching the one-candidate-at-a-time gate this test proves) while
    # the replacement thread sits 'configuring' (INFRA-303 Sol
    # correction 0bbc3600, C05). This is a synchronous test with no
    # event loop running, so the identity proof is driven via
    # ``asyncio.run`` right here, before the stale-generation admit
    # under test.
    asyncio.run(
        merger.configure_adopted_thread("demo", expected_thread_id="thr_new")
    )

    with pytest.raises(CandidateRejected, match="one"):
        admission(merger, tmp_path).admit(
            "demo", event, received_generation=2
        )

    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_identical_byte_replacement_still_admits(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """INFRA-411: a manifest republished BYTE-FOR-BYTE at a new inode --
    which is what restoring or relocating the state directory does to
    every manifest it holds -- IS the manifest the Reviewer judged, so
    admission proceeds with no operator action. A CONTENT change still
    fails closed on the registered digest."""

    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    path = tmp_path / "evt-1.json"
    raw = path.read_bytes()
    os.chmod(path, 0o644)
    path.unlink()
    path.write_bytes(raw)
    os.chmod(path, 0o444)

    admitted = admission(merger, tmp_path).admit(
        "demo", event, received_generation=1
    )

    assert isinstance(admitted, AdmittedCandidate)
    assert admitted.manifest == manifest()
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "admitted"


def test_a_content_change_still_blocks_admission(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """INFRA-411: the one blocking identity term. Different bytes under
    the same eventId refuse, and the wake is left delivered."""

    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    path = tmp_path / "evt-1.json"
    os.chmod(path, 0o644)
    path.write_text(path.read_text() + "\n")
    os.chmod(path, 0o444)

    with pytest.raises(CandidateRejected, match="digest"):
        admission(merger, tmp_path).admit(
            "demo", event, received_generation=1
        )

    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_rejects_an_undelivered_event(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    stored_channel(database)
    path = write_manifest(tmp_path, manifest(), head_sha=HEAD)
    snapshot = read_manifest_snapshot(path, root=tmp_path)
    event = wake_event_for(manifest(), path)
    merger.register_wake("demo", event, manifest=snapshot)

    with pytest.raises(CandidateRejected, match="one"):
        admission(merger, tmp_path).admit("demo", event, received_generation=1)


def test_a_deleted_branch_admits_only_with_a_proven_merged_pull(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """INFRA-217: GitHub deletes a merged candidate's branch.

    ``branch_head`` then resolves to "" and admission used to reject a
    candidate whose merge was already PROVEN — the production defect Sol
    found. An unresolvable branch is now excused ONLY by a proof that
    this exact reviewed SHA is an already-merged same-repository pull
    request targeting the integration branch.
    """

    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    calls: list[tuple[str, str, str]] = []

    def proof(project_key: str, branch: str, candidate_sha: str) -> bool:
        calls.append((project_key, branch, candidate_sha))
        return True

    admitted = CandidateAdmission(
        channels=merger,
        manifest_root=tmp_path,
        branch_head=lambda project_key, branch: "",
        base_policy=lambda project_key, base_sha: True,
        intake_gate=PassingGate(),
        merged_candidate_proof=proof,
    ).admit("demo", event, received_generation=1)

    assert admitted.manifest.candidate_sha == HEAD
    # The proof was asked about this exact candidate, not a guess.
    assert calls == [("demo", admitted.manifest.branch, HEAD)]


def test_a_deleted_branch_without_merge_proof_still_fails_closed(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """No proof, or a proof that refuses, keeps today's rejection."""

    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    with pytest.raises(CandidateRejected, match="current branch head"):
        admission(merger, tmp_path, head="").admit(
            "demo", event, received_generation=1
        )

    with pytest.raises(CandidateRejected, match="current branch head"):
        CandidateAdmission(
            channels=merger,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: "",
            base_policy=lambda project_key, base_sha: True,
            intake_gate=PassingGate(),
            merged_candidate_proof=lambda *args: False,
        ).admit("demo", event, received_generation=1)


def test_a_resolving_branch_at_another_commit_is_never_excused(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """Exact-head validation for OPEN candidates is preserved.

    A branch that resolves to a DIFFERENT commit is a stale candidate,
    and no merge proof may excuse it — the proof is never even consulted.
    """

    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    consulted: list[object] = []

    def proof(project_key: str, branch: str, candidate_sha: str) -> bool:
        consulted.append((project_key, branch, candidate_sha))
        return True

    with pytest.raises(CandidateRejected, match="current branch head"):
        CandidateAdmission(
            channels=merger,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: "f" * 40,
            base_policy=lambda project_key, base_sha: True,
            intake_gate=PassingGate(),
            merged_candidate_proof=proof,
        ).admit("demo", event, received_generation=1)

    assert consulted == []


def test_branch_head_failure_never_excuses_even_with_a_proven_merge(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """INFRA-217, Sol correction c02dc0fe: a fetch failure, authentication
    failure, or local Git resolution error is NEVER authoritative branch
    absence. It must fail closed exactly as an unknown/mismatched head
    does -- even when an exact merged pull request CAN be discovered --
    because only a ``BranchHead`` port returning "" (not raising) proves
    the remote genuinely has no such branch.
    """

    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    consulted: list[object] = []

    def proof(project_key: str, branch: str, candidate_sha: str) -> bool:
        consulted.append((project_key, branch, candidate_sha))
        return True

    def failing_branch_head(project_key: str, branch: str) -> str:
        raise BranchHeadUnknown("transient fetch/auth/local git failure")

    with pytest.raises(CandidateRejected, match="could not be determined"):
        CandidateAdmission(
            channels=merger,
            manifest_root=tmp_path,
            branch_head=failing_branch_head,
            base_policy=lambda project_key, base_sha: True,
            intake_gate=PassingGate(),
            merged_candidate_proof=proof,
        ).admit("demo", event, received_generation=1)

    # The proof is never even consulted -- indeterminate is not absence.
    assert consulted == []
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_validate_only_runs_every_check_with_zero_durable_writes(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """INFRA-217, Sol correction c02dc0fe: ``validate_only`` is the
    read-only prevalidation surface ``submit_review`` calls before
    persisting a submitted_verdicts row. A passing candidate returns the
    same :class:`AdmittedCandidate` shape as ``admit`` but performs no
    ``admit_wake`` write, so the wake stays 'delivered' and a subsequent
    real ``admit`` still succeeds exactly once.
    """

    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    validated = admission(merger, tmp_path).validate_only(
        "demo", event, received_generation=1
    )

    assert isinstance(validated, AdmittedCandidate)
    assert validated.manifest == manifest()
    # Zero durable writes: the wake is untouched by validation alone.
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"

    # The real admission still runs cleanly afterward, exactly once.
    admitted = admission(merger, tmp_path).admit("demo", event, received_generation=1)
    assert admitted.manifest == manifest()
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "admitted"


def test_validate_only_rejects_exactly_like_admit(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """A candidate that ``admit`` would reject is rejected identically by
    ``validate_only``, with zero durable writes either way.
    """

    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    with pytest.raises(CandidateRejected, match="current branch head"):
        admission(merger, tmp_path, head="f" * 40).validate_only(
            "demo", event, received_generation=1
        )

    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


# -- INFRA-200: administrative-drift hint ----------------------------------


class FakeAdmissionStore:
    """A minimal ``AdmissionStore`` double for exercising the drift hint
    independently of ``CodexMerger``'s real durable wiring.
    """

    def __init__(self, channel: ReviewerChannel, *, admits: bool = True) -> None:
        self._channel = channel
        self._admits = admits
        self.admit_calls: list[tuple[str, str, str, int]] = []
        self.stack_bindings: dict[str, Any] = {}

    def read_channel(self, project_key: str) -> ReviewerChannel | None:
        return self._channel

    def admit_wake(
        self,
        project_key: str,
        event: WakeEvent,
        *,
        thread_id: str,
        generation: int,
        manifest: Any,
        stack_binding: Any = None,
    ) -> bool:
        # INFRA-288, Sol correction b0507ba1 packet 2: the binding is
        # written by the admission compare-and-swap itself.
        self.admit_calls.append(
            (project_key, event.event_id, thread_id, generation)
        )
        self.stack_bindings[event.event_id] = stack_binding
        return self._admits

    def admitted_stack_binding(self, project_key: str, event_id: str) -> Any:
        return self.stack_bindings.get(event_id)


def _ready_channel(
    *, generation: int = 1, last_delivered_candidate_sha: str | None
) -> ReviewerChannel:
    return ReviewerChannel(
        project_key="demo",
        thread_id="thr_stored",
        generation=generation,
        state="ready",
        integration_branch="main",
        prior_thread_id=None,
        replacement_reason=None,
        last_delivered_event_id="evt-0",
        last_delivered_candidate_sha=last_delivered_candidate_sha,
        last_delivery_failure_at=None,
        heartbeat_enabled=False,
        contract_version=None,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
        model_verified_at="2026-09-02T00:00:00+00:00",
    )


def _standalone_wake(tmp_path: Path) -> WakeEvent:
    """Write the immutable manifest and its wake event with no durable
    ``CodexMerger`` registration -- the drift tests exercise
    ``CandidateAdmission`` against a bare :class:`FakeAdmissionStore`.
    """

    document = manifest()
    path = write_manifest(tmp_path, document, head_sha=HEAD)
    return wake_event_for(document, path)


def test_drift_hint_is_attached_when_a_describer_is_supplied(
    tmp_path: Path,
) -> None:
    event = _standalone_wake(tmp_path)
    previous_sha = "9" * 40
    channel = _ready_channel(last_delivered_candidate_sha=previous_sha)
    store = FakeAdmissionStore(channel)
    described = {
        previous_sha: ("tree-prev", ()),
        HEAD: ("tree-current", ("docs/guide.md",)),
    }

    def describe_candidate(candidate_sha: str) -> tuple[str, tuple[str, ...]]:
        return described[candidate_sha]

    admitted = CandidateAdmission(
        channels=store,
        manifest_root=tmp_path,
        branch_head=lambda project_key, branch: HEAD,
        base_policy=lambda project_key, base_sha: True,
        intake_gate=PassingGate(),
        describe_candidate=describe_candidate,
    ).admit("demo", event, received_generation=1)

    assert admitted.drift == DriftVerdict(
        kind="administrative",
        reason="only administrative paths changed",
        changed_paths=("docs/guide.md",),
    )
    assert store.admit_calls == [("demo", "evt-1", "thr_stored", 1)]


def test_omitting_describe_candidate_leaves_the_payload_unchanged(
    tmp_path: Path,
) -> None:
    event = _standalone_wake(tmp_path)
    channel = _ready_channel(last_delivered_candidate_sha=HEAD)
    store = FakeAdmissionStore(channel)

    admitted = CandidateAdmission(
        channels=store,
        manifest_root=tmp_path,
        branch_head=lambda project_key, branch: HEAD,
        base_policy=lambda project_key, base_sha: True,
        intake_gate=PassingGate(),
    ).admit("demo", event, received_generation=1)

    assert admitted.drift is None
    assert admitted.manifest == manifest()
    assert admitted.thread_id == "thr_stored"
    assert admitted.generation == 1


def test_stale_generation_wake_fails_closed_even_when_drift_is_administrative(
    tmp_path: Path,
) -> None:
    event = _standalone_wake(tmp_path)
    # The channel's live generation (3) does not match the received
    # generation (1) the caller passes below -- a stale wake -- even
    # though, were it reached, the describer would report no change at
    # all (an even weaker signal than "administrative-only").
    channel = _ready_channel(generation=3, last_delivered_candidate_sha="9" * 40)
    store = FakeAdmissionStore(channel)

    def describe_candidate(candidate_sha: str) -> tuple[str, tuple[str, ...]]:
        return ("same-tree", ())

    with pytest.raises(CandidateRejected, match="generation"):
        CandidateAdmission(
            channels=store,
            manifest_root=tmp_path,
            branch_head=lambda project_key, branch: HEAD,
            base_policy=lambda project_key, base_sha: True,
            intake_gate=PassingGate(),
            describe_candidate=describe_candidate,
        ).admit("demo", event, received_generation=1)

    assert store.admit_calls == []
def test_ready_pair_admits_as_before(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """Supplying ``teams`` changes nothing for a wake whose Sol channel
    identity matches the project's ready pair exactly."""

    stored_channel(database)
    seed_fable_cell(database)
    teams = ready_team(database)
    event = delivered_event(merger, tmp_path)

    admitted = admission(merger, tmp_path, teams=teams).admit(
        "demo", event, received_generation=1
    )

    assert isinstance(admitted, AdmittedCandidate)
    assert admitted.thread_id == "thr_stored"
    assert admitted.generation == 1
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "admitted"


def test_no_team_service_keeps_behavior_unchanged(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """``teams=None`` (the default) is exactly today's behavior: no
    project_teams row exists at all, and admission neither reads nor
    requires one."""

    stored_channel(database)
    event = delivered_event(merger, tmp_path)

    admitted = admission(merger, tmp_path).admit(
        "demo", event, received_generation=1
    )

    assert isinstance(admitted, AdmittedCandidate)
    assert database.scalar("SELECT COUNT(*) FROM project_teams") == 0
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "admitted"


def test_wake_to_stale_sol_generation_refuses_through_pair(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """The reviewer channel rotates to generation 2 (a replacement Sol
    thread/generation) while the durable ready pair is still bound to
    generation 1 -- a wake delivered against the now-current channel
    must refuse through the pair, exactly like the existing generation
    check refuses a wake that is itself stale against the channel."""

    stored_channel(database, generation=1)
    seed_fable_cell(database)
    teams = ready_team(database, sol_generation=1)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET generation = 2 WHERE project_key = 'demo'"
        )
    event = delivered_event(merger, tmp_path)

    with pytest.raises(CandidateRejected, match="pair"):
        admission(merger, tmp_path, teams=teams).admit(
            "demo", event, received_generation=2
        )

    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"
    assert database.scalar("SELECT COUNT(*) FROM project_teams") == 1
    live = teams.live_team("demo")
    assert live is not None
    assert live.sol_generation == 1


def test_candidate_admits_after_terminal_fable_cell_is_reconciled(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """A terminal Fable member is replaced in the pair before intake."""

    stored_channel(database)
    seed_fable_cell(database, cell_id="cell-a")
    teams = ready_team(database, cell_id="cell-a")
    assert teams.live_team("demo").state == "ready"  # type: ignore[union-attr]

    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'released' WHERE cell_id = 'cell-a'"
        )
    seed_fable_cell(database, cell_id="cell-b")
    recovered = teams.reconcile_existing(
        "demo",
        repo_path="/repo/demo",
        integration_branch="main",
        cell=("cell-b", "sess-fable-1", "max-c"),
        channel=None,
        channel_proven=False,
    )
    assert recovered is not None
    assert recovered.state == "ready"
    assert recovered.generation == 2
    assert recovered.fable_cell_id == "cell-b"

    event = delivered_event(merger, tmp_path)

    admitted = admission(merger, tmp_path, teams=teams).admit(
        "demo", event, received_generation=1
    )

    assert isinstance(admitted, AdmittedCandidate)
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "admitted"
    live = teams.live_team("demo")
    assert live is not None
    assert live == recovered


# --- TerminalParentGate (INFRA-274, acceptance 7) --------------------------


def _seed_admitted_issue_state(
    database: Database, *, issue_id: str = "ENG-9", state: str = "in_development"
) -> None:
    stamp = "2026-08-28T12:00:00+00:00"
    database.execute(
        "INSERT INTO admitted_issues("
        "issue_id, project_key, priority, state, instruction_id, "
        "dependency_ready, overlap_risk, admitted_at, updated_at"
        ") VALUES (?, 'demo', 2, ?, ?, 1, 0, ?, ?)",
        (issue_id, state, f"chat-{issue_id}", stamp, stamp),
    )


def test_terminal_parent_gate_admits_an_active_issue(database: Database) -> None:
    _seed_admitted_issue_state(database, state="in_development")
    gate = TerminalParentGate(database)

    gate.validate("demo", manifest())


def test_terminal_parent_gate_rejects_a_done_issue(database: Database) -> None:
    _seed_admitted_issue_state(database, state="done")
    gate = TerminalParentGate(database)

    with pytest.raises(CandidateRejected) as excinfo:
        gate.validate("demo", manifest())
    assert "scope_required" in str(excinfo.value)
    assert "ENG-9" in str(excinfo.value)


def test_terminal_parent_gate_rejects_an_unknown_issue(database: Database) -> None:
    # No ``admitted_issues`` row at all -- ``issue_execution_active``
    # reports ``ISSUE_UNKNOWN``, never treated as active.
    gate = TerminalParentGate(database)

    with pytest.raises(CandidateRejected) as excinfo:
        gate.validate("demo", manifest())
    assert "scope_required" in str(excinfo.value)


def test_terminal_parent_gate_admits_a_same_scope_reopened_issue(
    database: Database,
) -> None:
    """A ``same_scope`` disposition returns the parent to
    ``in_development`` (``residual_dispositions.py``'s own write) --
    ``issue_execution_active`` reports it active again with no special
    casing needed here at all."""

    _seed_admitted_issue_state(database, state="post_merge_acceptance")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' "
            "WHERE issue_id = 'ENG-9'"
        )
    gate = TerminalParentGate(database)

    gate.validate("demo", manifest())


def test_terminal_parent_gate_ignores_a_candidate_with_no_linear_issues(
    database: Database,
) -> None:
    empty = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-1",
        status="FABLE_READY",
        candidate_sha=HEAD,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=(),
        changed_files=("src/app.py",),
        verification=(),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )
    gate = TerminalParentGate(database)

    gate.validate("demo", empty)


# --- INFRA-293 (Sol fdcbbeb4 C01): turn-time admission requires provenance


def test_admission_refuses_a_candidate_without_complete_provenance(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    """With the production gate wired, a delivered wake whose candidate has
    no (or partial) immutable implementer provenance is refused with the
    typed reason before the durable admission compare-and-swap; the wake
    stays ``delivered``. With complete provenance it admits as before."""

    from hermes_orchestrator.review_intake import ProvenanceRejected
    from hermes_orchestrator.role_packages import (
        PROVENANCE_MISSING,
        PROVENANCE_PARTIAL,
        RolePackageStore,
    )

    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    store = RolePackageStore(database)
    gated = admission(merger, tmp_path)
    gated._provenance_gate = store.implementer_blocker

    with pytest.raises(ProvenanceRejected) as missing:
        gated.admit("demo", event, received_generation=1)
    assert missing.value.reason_code == PROVENANCE_MISSING
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"

    with database.transaction() as connection:
        store.record_provenance_in(
            connection,
            candidate_sha=manifest().candidate_sha,
            project_key="demo",
            issue_id=event.issue_id,
            event_id="evt-1",
            software_revision="a1b2c3d",
        )
    with pytest.raises(ProvenanceRejected) as partial:
        gated.admit("demo", event, received_generation=1)
    assert partial.value.reason_code == PROVENANCE_PARTIAL
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "delivered"


def test_admission_admits_a_candidate_with_complete_provenance(
    merger: CodexMerger, database: Database, tmp_path: Path
) -> None:
    from hermes_orchestrator.role_packages import (
        RolePackageSource,
        RolePackageStore,
        resolve_snapshot,
    )

    stored_channel(database)
    event = delivered_event(merger, tmp_path)
    store = RolePackageStore(database)
    snapshot = resolve_snapshot(
        RolePackageSource(
            package_id="implementer-v1",
            role="implementer",
            instructions="do the work",
            required_skills=(),
            optional_skills=(),
            goal="ship it",
            policy={},
            binding={},
        )
    )
    store.bind("cell-1", 1, snapshot)
    store.record_provenance(
        candidate_sha=manifest().candidate_sha,
        project_key="demo",
        issue_id=event.issue_id,
        event_id="evt-1",
        implementer_seat_id="cell-1",
        implementer_generation=1,
        implementer_package_hash=snapshot.content_hash,
    )
    gated = admission(merger, tmp_path)
    gated._provenance_gate = store.implementer_blocker

    admitted = gated.admit("demo", event, received_generation=1)

    assert isinstance(admitted, AdmittedCandidate)
    assert database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
    ) == "admitted"



# --- INFRA-288: stack-base-unproven intake outcome --------------------------


def test_stack_base_unproven_is_a_candidate_rejected_subclass() -> None:
    """The typed, self-resolving stack-admission wait is still, at its
    root, a ``CandidateRejected`` -- any caller matching the broad
    exception still catches it, and the narrower type is only for a
    caller (``emission._intake``) that wants the finer classification."""

    assert issubclass(StackBaseUnproven, CandidateRejected)
    error = StackBaseUnproven("base not yet proven")
    assert isinstance(error, CandidateRejected)


def test_composite_intake_gate_propagates_stack_base_unproven() -> None:
    """``CompositeIntakeGate`` never special-cases an exception type --
    it just runs gates in order and lets the first fail-closed raise
    propagate, so a new typed outcome needs no change there."""

    class RaisingGate:
        def validate(self, project_key: str, candidate: object) -> None:
            raise StackBaseUnproven("the aggregate PR head has not caught up")

    gate = CompositeIntakeGate((RaisingGate(),))
    with pytest.raises(StackBaseUnproven):
        gate.validate("demo", object())


# --- INFRA-372: queue admission (validate_enqueue) ---------------------------


class EnqueueAwareGate:
    """Models ``merge.GitHubIntakeGate``: a full ``validate`` (INTEGRATION)
    that refuses a branch-mismatched stack candidate outright, and a
    narrower ``validate_enqueue`` (QUEUE ADMISSION) that admits it."""

    def __init__(self) -> None:
        self.validate_calls: list[object] = []
        self.validate_enqueue_calls: list[object] = []

    def validate(self, project_key: str, candidate: object) -> None:
        self.validate_calls.append(candidate)
        raise StackBaseUnproven("the aggregate PR head has not caught up")

    def validate_enqueue(self, project_key: str, candidate: object) -> None:
        self.validate_enqueue_calls.append(candidate)
        return None


class ValidateOnlyGate:
    """Models a gate with no notion of enqueue at all (``CircleCiIntakeGate``,
    :class:`TerminalParentGate`, and every plain-``IntakeGate`` test
    double): ``CompositeIntakeGate.validate_enqueue`` must fall back to its
    ordinary ``validate`` unchanged."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[object] = []

    def validate(self, project_key: str, candidate: object) -> None:
        self.calls.append(candidate)
        if self.error is not None:
            raise self.error


def test_validate_enqueue_prefers_a_gates_own_enqueue_method() -> None:
    """A composed gate that defines ``validate_enqueue`` is asked THAT
    question at enqueue time, never its stricter ``validate`` -- the exact
    mechanism that lets an independent corrected candidate (1ALL-3281,
    1ALL-3387, 1ALL-3355) durably enqueue behind PR2's open aggregate
    instead of being refused before it is ever registered."""

    gate = EnqueueAwareGate()
    composite = CompositeIntakeGate((gate,))
    assert composite.validate_enqueue("demo", "candidate-1") is None
    assert gate.validate_enqueue_calls == ["candidate-1"]
    assert gate.validate_calls == []


def test_validate_enqueue_falls_back_to_validate_when_unsupported() -> None:
    """A gate with no ``validate_enqueue`` (every existing composed gate
    and test double) is run through its ordinary ``validate`` -- so a
    genuinely blocking refusal (CI reconciliation, the terminal-parent
    gate, or a bare ``OpenPullRequestOccupied`` double) still refuses at
    enqueue exactly as it always has."""

    gate = ValidateOnlyGate(CandidateRejected("ci reconciliation pending"))
    composite = CompositeIntakeGate((gate,))
    with pytest.raises(CandidateRejected, match="ci reconciliation pending"):
        composite.validate_enqueue("demo", "candidate-1")
    assert gate.calls == ["candidate-1"]


def test_validate_enqueue_runs_every_gate_in_order() -> None:
    """Mixed composition (INFRA-164's CI gate, unaware of enqueue, ahead
    of the GitHub gate, aware of it) -- both still run, in order, exactly
    as ``validate`` does; the fallback gate's clean pass never short-
    circuits the aware gate's own check."""

    ci_like = ValidateOnlyGate(None)
    github_like = EnqueueAwareGate()
    composite = CompositeIntakeGate((ci_like, github_like))
    assert composite.validate_enqueue("demo", "candidate-1") is None
    assert ci_like.calls == ["candidate-1"]
    assert github_like.validate_enqueue_calls == ["candidate-1"]
    assert github_like.validate_calls == []


def test_validate_enqueue_still_propagates_a_genuine_enqueue_refusal() -> None:
    """A gate's own ``validate_enqueue`` may still refuse (two open pull
    requests; no live aggregate at all) -- ``CompositeIntakeGate`` never
    swallows it."""

    class RefusingEnqueueGate:
        def validate(self, project_key: str, candidate: object) -> None:
            raise AssertionError("validate_enqueue must be preferred")

        def validate_enqueue(self, project_key: str, candidate: object) -> None:
            raise CandidateRejected("at most one open pull request")

    composite = CompositeIntakeGate((RefusingEnqueueGate(),))
    with pytest.raises(CandidateRejected, match="at most one open pull request"):
        composite.validate_enqueue("demo", "candidate-1")


# --- INFRA-404: a pull-request-slot wait never stops the composition --------


def test_validate_enqueue_returns_a_slot_wait_and_still_runs_later_gates() -> None:
    """INFRA-404: an occupied slot is a WAIT, not a refusal -- but it must
    never let the candidate skip a gate ordered after the GitHub one. The
    wait (returned by ``validate_enqueue`` or raised typed from a plain
    ``validate``) is returned only after EVERY later gate ran clean."""

    from hermes_orchestrator.review_intake import (
        EnqueueWait,
        OpenPullRequestOccupied,
        PullRequestMergeabilityUnknown,
    )

    class WaitingGate:
        def validate(self, project_key: str, candidate: object) -> None:
            raise AssertionError("validate_enqueue must be preferred")

        def validate_enqueue(self, project_key: str, candidate: object) -> object:
            return EnqueueWait(
                code="open_pull_request", detail="occupied by #7", pr_number=7
            )

    later = ValidateOnlyGate(None)
    waited = CompositeIntakeGate((WaitingGate(), later)).validate_enqueue(
        "demo", "candidate-1"
    )
    assert waited == EnqueueWait(
        code="open_pull_request", detail="occupied by #7", pr_number=7
    )
    assert later.calls == ["candidate-1"]

    for error, intake in (
        (OpenPullRequestOccupied("occupied", pr_number=8), "queued_open_pull_request"),
        (
            PullRequestMergeabilityUnknown("uncomputed", pr_number=9),
            "queued_mergeability_unknown",
        ),
    ):
        later = ValidateOnlyGate(None)
        waited = CompositeIntakeGate(
            (ValidateOnlyGate(error), later)
        ).validate_enqueue("demo", "candidate-1")
        assert waited is not None
        assert waited.intake == intake
        assert waited.pr_number == error.pr_number
        assert later.calls == ["candidate-1"]


def test_a_later_gates_refusal_wins_over_an_earlier_slot_wait() -> None:
    """INFRA-404: queued behind an occupied slot, a candidate for a
    terminal parent (``TerminalParentGate`` runs last in production) is
    still REFUSED -- the wait never launders a structural refusal."""

    from hermes_orchestrator.review_intake import OpenPullRequestOccupied

    composite = CompositeIntakeGate(
        (
            ValidateOnlyGate(OpenPullRequestOccupied("occupied", pr_number=8)),
            ValidateOnlyGate(CandidateRejected("issue execution is inactive")),
        )
    )
    with pytest.raises(CandidateRejected, match="issue execution is inactive"):
        composite.validate_enqueue("demo", "candidate-1")


def test_validate_still_raises_the_slot_wait_at_integration() -> None:
    """INTEGRATION is unweakened: ``validate`` never converts the typed
    wait; turn-time admission and settlement keep their retry semantics."""

    from hermes_orchestrator.review_intake import OpenPullRequestOccupied

    composite = CompositeIntakeGate(
        (ValidateOnlyGate(OpenPullRequestOccupied("occupied", pr_number=8)),)
    )
    with pytest.raises(OpenPullRequestOccupied):
        composite.validate("demo", "candidate-1")
