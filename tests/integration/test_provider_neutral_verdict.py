"""INFRA-393 slice 1: a provider-neutral caller settles a delivered
candidate's verdict through the unmodified, transport-free
``MergerTurnService.submit_review`` -- zero production change.

The issue's coupling map (September 20) already found ``submit_review``
transport-free: it proves ``--thread``/``--generation`` only against the
durable ``reviewer_channels`` row, never against a live Codex App-Server
session. This module is the promised proof, built the same way
``tests/integration/test_fable_ready_acceptance.py`` builds its
production-composed suite (``ProductionShapedFlow`` -- the real manifest
writer, the real ``codex queue`` delivery adapter over a fake process, the
real turn service, review service, merge state machine, CI window, and QA
router), plus the same production-shaped CLI entry point
``tests/test_cli.py`` drives for ``submit-review``.

Delivery (the candidate reaching the Codex thread) and admission proof
stay exactly what they are today -- Codex-specific, and out of this
slice's scope entirely. What this module proves is narrower and
sufficient: once a candidate is delivered and its wake is outstanding, a
caller with NO reference to the flow's fake App-Server RPC, queue-process
factory, or queue RPC -- built only from durable reads (the reviewer
channel binding, the outstanding wake, and the same confined immutable
manifest ``submit_review`` itself re-reads) -- can settle the identical
verdict, and every durably written table ends up in the identical shape a
Codex-submitted verdict leaves it in.

``ProviderNeutralVerdict`` is deliberately not a new adapter: it is a thin
proof harness that discovers its own arguments the way an operator
already could (``CodexMerger.read_channel`` and
``MergerTurnService.outstanding_wake`` are already read from inside
``cli.py`` itself, in ``_settle_idle_merger_thread``), then calls the one
unmodified entry point every reviewing seat -- Codex or otherwise -- must
go through.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.manifests import read_manifest_snapshot
from hermes_orchestrator.merger_turns import (
    MergerTurnService,
    SubmissionRejected,
    TurnOutcome,
)
from tests import test_review_holds as holds
from tests.integration.test_fable_ready_acceptance import (
    REPOSITORY,
    SHA_A,
    SHA_B,
    ProductionShapedFlow,
    merge_sha_for,
)
from tests.test_cli import invoke

# -- whole-row comparison: excluded columns -----------------------------
#
# Every column below is either a wall-clock timestamp or a value minted
# fresh per submission for a reason that has nothing to do with WHO
# submitted the verdict: a random settlement/lease/correction id
# (``uuid4().hex`` in settlement.py / lead_outbox.py), a merge-lease
# owner token, or this test's own on-disk manifest identity (two
# independent ``tmp_path`` trees never share a device/inode). Every other
# column -- including the deterministic business identity columns
# (event_id, review_id, thread_id, candidate_sha, state, branch, ...) --
# is compared exactly, because those are precisely what this proof claims
# stay identical.

REVIEWS_EXCLUDE = frozenset({"created_at", "updated_at"})
SETTLEMENTS_EXCLUDE = frozenset(
    {"settlement_id", "owner_token", "lease_expires_at", "created_at", "updated_at"}
)
WAKE_EXCLUDE = frozenset(
    {
        "manifest_path",
        "manifest_device",
        "manifest_inode",
        "manifest_size",
        "manifest_mtime_ns",
        "manifest_mode",
        "claim_token",
        "claim_expires_at",
        "created_at",
        "updated_at",
        # INFRA-301 dispatch-receipt/admission-proof columns
        # (migration 0091): ``dispatch_key``/``input_digest`` are hashes
        # of the rendered wake envelope, which embeds ``manifest_path``
        # (see ``WakeEvent.render``) -- an on-disk path that differs
        # between the two independent ``tmp_path`` trees this proof
        # stages, by construction, not by anything either caller did.
        # ``admission_proof_json`` embeds the same queue-item text.
        "dispatch_key",
        "input_digest",
        "admission_proof_json",
    }
)
VERDICTS_EXCLUDE = frozenset({"created_at", "updated_at"})
LEDGER_EXCLUDE = frozenset({"recorded_at", "updated_at"})

#: Tables read whole (every column, no exclusions) for the zero-write
#: refusal and replay proofs -- a refusal or a replay must change nothing
#: in any of these, timestamps included, so no normalization applies.
ZERO_WRITE_TABLES = (
    "reviews",
    "merge_settlements",
    "submitted_verdicts",
    "wake_deliveries",
    "lead_corrections",
    "ci_merge_ledger",
    "reviewer_channels",
    "events",
)


def _fetch_row(
    database: Any, table: str, *, event_id: str, project_key: str = "demo"
) -> dict[str, Any] | None:
    row = database.execute(
        f"SELECT * FROM {table} WHERE project_key = ? AND event_id = ?",
        (project_key, event_id),
    ).fetchone()
    return dict(row) if row is not None else None


def _fetch_ledger_row(
    database: Any, *, merge_sha: str, project_key: str = "demo"
) -> dict[str, Any] | None:
    row = database.execute(
        "SELECT * FROM ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
        (project_key, merge_sha),
    ).fetchone()
    return dict(row) if row is not None else None


def _normalized(row: dict[str, Any], exclude: frozenset[str]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key not in exclude}


def _snapshot(database: Any, tables: tuple[str, ...]) -> dict[str, list[str]]:
    """A whole-database, order-independent snapshot of ``tables``.

    Each row is canonicalized to a JSON string (``sort_keys=True``) so
    the comparison never has to order raw column values directly --
    several columns mix ``None`` with strings/ints across rows, which
    ``sorted()`` on raw tuples cannot compare.
    """

    snapshot: dict[str, list[str]] = {}
    for table in tables:
        rows = database.execute(f"SELECT * FROM {table}").fetchall()
        snapshot[table] = sorted(
            json.dumps(dict(row), sort_keys=True, default=str) for row in rows
        )
    return snapshot


def _mkdir(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    return path


async def _staged_pair(
    tmp_path: Path, *, issue_id: str, sha: str, pr_number: int
) -> tuple[ProductionShapedFlow, ProductionShapedFlow, str, Any]:
    """Two independently built, identically staged production flows.

    Both flows use the same frozen clock (``NOW``) as
    ``ProductionShapedFlow`` and the same issue/sha/pr identity, so the
    deterministic identity ``emission.py`` derives from them (event_id,
    review_id, channel thread_id/generation after ``ensure_thread``) is
    byte-identical across the two independent databases -- proven by the
    assertion below, not assumed.
    """

    codex_flow = ProductionShapedFlow(_mkdir(tmp_path, "codex"))
    claude_flow = ProductionShapedFlow(_mkdir(tmp_path, "claude"))
    await codex_flow.merger.ensure_thread("demo")
    await claude_flow.merger.ensure_thread("demo")
    codex_branch = codex_flow.stage(issue_id, sha, pr_number=pr_number)
    claude_branch = claude_flow.stage(issue_id, sha, pr_number=pr_number)
    codex_emitted = await codex_flow.emitter.emit(
        "demo", issue_id, verification=(("uv run pytest -q", "passed"),)
    )
    claude_emitted = await claude_flow.emitter.emit(
        "demo", issue_id, verification=(("uv run pytest -q", "passed"),)
    )
    assert codex_branch == claude_branch
    assert codex_emitted.event.event_id == claude_emitted.event.event_id
    codex_channel = codex_flow.merger.read_channel("demo")
    claude_channel = claude_flow.merger.read_channel("demo")
    assert codex_channel is not None and claude_channel is not None
    assert (codex_channel.thread_id, codex_channel.generation) == (
        claude_channel.thread_id,
        claude_channel.generation,
    )
    return codex_flow, claude_flow, codex_branch, codex_emitted.event


@dataclass(frozen=True)
class ProviderNeutralVerdict:
    """A reviewing seat's arguments, discovered with zero transport.

    Holds no reference to the flow's fake App-Server RPC
    (``flow.rpc``/``FakeRpc``), its queue-process factory
    (``flow.processes``), or its queue RPC (``flow.queue_rpc``/
    ``_FlowQueueRpc``) -- only a ``MergerTurnService`` (to read the
    outstanding wake and call ``submit_review`` itself) and the plain
    durable/document values discovered below. Nothing here is Codex- or
    provider-specific.
    """

    turns: MergerTurnService
    thread_id: str
    generation: int
    event_id: str
    issue_id: str
    candidate_sha: str
    branch: str

    @classmethod
    def discover(
        cls,
        *,
        merger: CodexMerger,
        turns: MergerTurnService,
        manifest_root: Path,
        project_key: str,
    ) -> ProviderNeutralVerdict:
        """Discover a verdict's arguments from durable state alone.

        ``CodexMerger.read_channel`` is a single SELECT against
        ``reviewer_channels`` with "no provider effect" (its own
        docstring); ``MergerTurnService.outstanding_wake`` reads
        ``wake_deliveries``/``reviews``/``merge_settlements``. Both are
        already used this same way, for this same purpose, from inside
        ``cli.py`` (``_settle_idle_merger_thread``, ~L3392-3395) -- this
        is not a new read path invented for the proof. The manifest read
        is the identical confined, digest-checked read ``submit_review``
        performs internally before validating the verdict document.
        """

        channel = merger.read_channel(project_key)
        if channel is None or channel.state != "ready":
            raise AssertionError(
                f"reviewer channel for {project_key!r} is not ready"
            )
        outstanding = turns.outstanding_wake(project_key)
        if outstanding is None:
            raise AssertionError(f"no outstanding wake for {project_key!r}")
        event, _state = outstanding
        snapshot = read_manifest_snapshot(
            Path(event.manifest_path),
            root=manifest_root,
            expected_digest=event.manifest_digest,
        )
        return cls(
            turns=turns,
            thread_id=channel.thread_id,
            generation=channel.generation,
            event_id=event.event_id,
            issue_id=event.issue_id,
            candidate_sha=event.candidate_sha,
            branch=snapshot.manifest.branch,
        )

    def verdict_document(self, repository: str, *, defect: bool = False) -> str:
        """Build the reviewer verdict document from discovered state only.

        Mirrors ``ProductionShapedFlow.verdict`` byte-for-byte (same
        keys, same packet shape) so a control run and this run submit
        literally identical ``verdict_json`` bytes when neither
        overrides anything.
        """

        document: dict[str, Any] = {
            "verdict": "corrections_required" if defect else "approved",
            "repository": repository,
            "branch": self.branch,
            "reviewed_sha": self.candidate_sha,
            "packets": [],
        }
        if defect:
            document["packets"] = [
                {
                    "severity": "Important",
                    "repository": repository,
                    "branch": self.branch,
                    "reviewed_sha": self.candidate_sha,
                    "evidence": "no regression test for the stale replay",
                    "acceptance_criterion": "replay is covered",
                    "required_correction": "add the regression test",
                    "required_tests": ["test_stale_replay"],
                }
            ]
        return json.dumps(document)

    async def submit(
        self,
        project_key: str,
        repository: str,
        *,
        defect: bool = False,
        failed_check: str | None = None,
        thread_id: str | None = None,
        generation: int | None = None,
        candidate_sha: str | None = None,
        event_id: str | None = None,
        issue_id: str | None = None,
        verdict_json: str | None = None,
    ) -> TurnOutcome:
        """Submit through the one unmodified entry point.

        Every keyword lets a refusal test override exactly one field away
        from the discovered, correct binding; omitted keywords fall back
        to what ``discover`` found.
        """

        document = (
            verdict_json
            if verdict_json is not None
            else self.verdict_document(repository, defect=defect)
        )
        return await self.turns.submit_review(
            project_key,
            issue_id=issue_id if issue_id is not None else self.issue_id,
            event_id=event_id if event_id is not None else self.event_id,
            candidate_sha=(
                candidate_sha if candidate_sha is not None else self.candidate_sha
            ),
            reviewed_thread_id=(
                thread_id if thread_id is not None else self.thread_id
            ),
            reviewed_generation=(
                self.generation if generation is None else generation
            ),
            verdict_json=document,
            failed_check=failed_check,
        )


def test_approved_verdict_settles_identically_through_provider_neutral_caller(
    tmp_path: Path,
) -> None:
    codex_flow, claude_flow, branch, event = asyncio.run(
        _staged_pair(tmp_path, issue_id="ENG-9", sha=SHA_A, pr_number=14)
    )
    try:
        control = asyncio.run(
            codex_flow.submit(
                "ENG-9",
                event.event_id,
                SHA_A,
                codex_flow.verdict(SHA_A, branch, 14),
            )
        )
        assert control.kind == "merged"

        caller = ProviderNeutralVerdict.discover(
            merger=claude_flow.merger,
            turns=claude_flow.turns,
            manifest_root=claude_flow.manifest_root,
            project_key="demo",
        )
        assert caller.event_id == event.event_id
        assert caller.branch == branch

        rpc_before = len(claude_flow.rpc.requests)
        queue_before = len(claude_flow.queue_rpc.requests)
        claude_outcome = asyncio.run(caller.submit("demo", REPOSITORY, defect=False))
        # Transport-free, proven: submitting through this caller -- which
        # never touched flow.rpc/flow.queue_rpc at all -- recorded zero
        # additional calls on either fake during the whole submission.
        assert len(claude_flow.rpc.requests) == rpc_before
        assert len(claude_flow.queue_rpc.requests) == queue_before

        # The frozen-clock, deterministic-id business identity makes the
        # two TurnOutcome values comparable directly, not just their kind.
        assert claude_outcome == control

        for table, exclude in (
            ("reviews", REVIEWS_EXCLUDE),
            ("merge_settlements", SETTLEMENTS_EXCLUDE),
            ("wake_deliveries", WAKE_EXCLUDE),
            ("submitted_verdicts", VERDICTS_EXCLUDE),
        ):
            codex_row = _fetch_row(codex_flow.database, table, event_id=event.event_id)
            claude_row = _fetch_row(
                claude_flow.database, table, event_id=event.event_id
            )
            assert codex_row is not None, table
            assert claude_row is not None, table
            assert _normalized(codex_row, exclude) == _normalized(
                claude_row, exclude
            ), table

        merge_sha = merge_sha_for(SHA_A)
        codex_ledger = _fetch_ledger_row(codex_flow.database, merge_sha=merge_sha)
        claude_ledger = _fetch_ledger_row(claude_flow.database, merge_sha=merge_sha)
        assert codex_ledger is not None and claude_ledger is not None
        assert _normalized(codex_ledger, LEDGER_EXCLUDE) == _normalized(
            claude_ledger, LEDGER_EXCLUDE
        )
    finally:
        codex_flow.close()
        claude_flow.close()


def test_corrections_required_settles_identically_through_provider_neutral_caller(
    tmp_path: Path,
) -> None:
    codex_flow, claude_flow, branch, event = asyncio.run(
        _staged_pair(tmp_path, issue_id="ENG-10", sha=SHA_A, pr_number=15)
    )
    try:
        control = asyncio.run(
            codex_flow.submit(
                "ENG-10",
                event.event_id,
                SHA_A,
                codex_flow.verdict(SHA_A, branch, 15, defect=True),
            )
        )
        assert control.kind == "corrections_required"

        caller = ProviderNeutralVerdict.discover(
            merger=claude_flow.merger,
            turns=claude_flow.turns,
            manifest_root=claude_flow.manifest_root,
            project_key="demo",
        )
        rpc_before = len(claude_flow.rpc.requests)
        queue_before = len(claude_flow.queue_rpc.requests)
        claude_outcome = asyncio.run(caller.submit("demo", REPOSITORY, defect=True))
        assert len(claude_flow.rpc.requests) == rpc_before
        assert len(claude_flow.queue_rpc.requests) == queue_before

        assert claude_outcome == control
        assert claude_outcome.kind == "corrections_required"
        assert claude_flow.github.merge_calls == []

        for table, exclude in (
            ("reviews", REVIEWS_EXCLUDE),
            ("wake_deliveries", WAKE_EXCLUDE),
            ("submitted_verdicts", VERDICTS_EXCLUDE),
        ):
            codex_row = _fetch_row(codex_flow.database, table, event_id=event.event_id)
            claude_row = _fetch_row(
                claude_flow.database, table, event_id=event.event_id
            )
            assert _normalized(codex_row, exclude) == _normalized(
                claude_row, exclude
            ), table

        assert (
            _fetch_row(
                codex_flow.database, "merge_settlements", event_id=event.event_id
            )
            is None
        )
        assert (
            _fetch_row(
                claude_flow.database, "merge_settlements", event_id=event.event_id
            )
            is None
        )

        # The lead-correction packet: the Linear return is journaled at
        # submission, applied at the next settlement-resume boundary --
        # exactly as the Codex-path test
        # (test_defect_returns_packet_via_outbox_then_correction_routes_to_ryan)
        # exercises it.
        asyncio.run(codex_flow.reviews.resume_settlements("demo"))
        asyncio.run(claude_flow.reviews.resume_settlements("demo"))
        codex_pending = codex_flow.outbox.pending("demo")
        claude_pending = claude_flow.outbox.pending("demo")
        assert len(codex_pending) == 1
        assert len(claude_pending) == 1
        codex_packet = codex_pending[0].as_dict()
        claude_packet = claude_pending[0].as_dict()
        for key in ("correction_id", "created_at"):
            codex_packet.pop(key, None)
            claude_packet.pop(key, None)
        assert codex_packet == claude_packet
        assert codex_flow.linear.targets[-1] == claude_flow.linear.targets[-1]
    finally:
        codex_flow.close()
        claude_flow.close()


def test_provider_neutral_caller_refusals_are_zero_write(tmp_path: Path) -> None:
    flow = ProductionShapedFlow(tmp_path)
    try:
        # Channel not ready: ``ensure_thread`` never ran, so the legacy
        # channel is still 'configuring'.
        before = _snapshot(flow.database, ZERO_WRITE_TABLES)
        with pytest.raises(SubmissionRejected, match="reviewer channel is not ready"):
            asyncio.run(
                flow.turns.submit_review(
                    "demo",
                    issue_id="ENG-9",
                    event_id="evt-none",
                    candidate_sha=SHA_A,
                    reviewed_thread_id="thr_legacy",
                    reviewed_generation=1,
                    verdict_json="{}",
                )
            )
        assert _snapshot(flow.database, ZERO_WRITE_TABLES) == before

        asyncio.run(flow.merger.ensure_thread("demo"))
        flow.stage("ENG-9", SHA_A, pr_number=14)
        asyncio.run(
            flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
        )
        caller = ProviderNeutralVerdict.discover(
            merger=flow.merger,
            turns=flow.turns,
            manifest_root=flow.manifest_root,
            project_key="demo",
        )
        approved = caller.verdict_document(REPOSITORY, defect=False)

        # A second, distinct candidate for a DIFFERENT issue -- its
        # implementer provenance is captured at emission (INFRA-293) even
        # though it stays queued 'pending' behind ENG-9's outstanding
        # wake (the one-candidate-at-a-time gate). SHA_B is used below to
        # prove the outstanding-wake mismatch refusal specifically, not
        # the (separately gated, separately tested) provenance refusal --
        # a bare, never-emitted SHA_B would hit
        # ``implementer_provenance_blocker`` first instead.
        flow.stage("ENG-11", SHA_B, pr_number=21)
        second = asyncio.run(
            flow.emitter.emit("demo", "ENG-11", verification=(("t", "ok"),))
        )
        assert second.delivery.delivered is False

        cases = (
            ("wrong thread", {"thread_id": "thr_other"}, "reviewer-channel"),
            (
                "stale generation",
                {"generation": caller.generation + 1},
                "reviewer-channel",
            ),
            (
                "stale candidate sha",
                {"issue_id": "ENG-11", "candidate_sha": SHA_B},
                "outstanding wake's issue or candidate SHA",
            ),
        )
        for name, override, message in cases:
            before = _snapshot(flow.database, ZERO_WRITE_TABLES)
            with pytest.raises(SubmissionRejected, match=re.escape(message)):
                asyncio.run(
                    caller.submit(
                        "demo",
                        REPOSITORY,
                        verdict_json=approved,
                        **override,
                    )
                )
            assert _snapshot(flow.database, ZERO_WRITE_TABLES) == before, name

        # Confirm the wake is still genuinely outstanding after every
        # refusal above -- nothing was silently consumed.
        assert flow.turns.outstanding_wake("demo") is not None
    finally:
        flow.close()


def test_provider_neutral_caller_replay_is_idempotent(tmp_path: Path) -> None:
    flow = ProductionShapedFlow(tmp_path)
    try:
        asyncio.run(flow.merger.ensure_thread("demo"))
        flow.stage("ENG-9", SHA_A, pr_number=14)
        asyncio.run(
            flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
        )
        caller = ProviderNeutralVerdict.discover(
            merger=flow.merger,
            turns=flow.turns,
            manifest_root=flow.manifest_root,
            project_key="demo",
        )
        first = asyncio.run(caller.submit("demo", REPOSITORY, defect=False))
        assert first.kind == "merged"

        before = _snapshot(flow.database, ZERO_WRITE_TABLES)
        second = asyncio.run(caller.submit("demo", REPOSITORY, defect=False))
        assert second == first
        assert _snapshot(flow.database, ZERO_WRITE_TABLES) == before
        # The replay settled nothing new -- exactly one merge ever ran.
        assert len(flow.github.merge_calls) == 1
    finally:
        flow.close()


def test_submit_review_cli_entry_point_settles_an_approved_verdict_via_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The operator-facing ``submit-review`` command, driven through the
    real ``hermes_orchestrator.cli.main`` entry point (exactly as
    ``tests/test_cli.py`` drives it), reading the verdict from stdin
    (``--verdict -``) -- proving the command needs no App Server for a
    caller with no thread of its own.
    """

    from hermes_orchestrator import cli as cli_module

    flow = ProductionShapedFlow(tmp_path)
    try:
        asyncio.run(flow.merger.ensure_thread("demo"))
        flow.stage("ENG-9", SHA_A, pr_number=14)
        emitted = asyncio.run(
            flow.emitter.emit(
                "demo", "ENG-9", verification=(("uv run pytest -q", "passed"),)
            )
        )
        caller = ProviderNeutralVerdict.discover(
            merger=flow.merger,
            turns=flow.turns,
            manifest_root=flow.manifest_root,
            project_key="demo",
        )
        verdict_json = caller.verdict_document(REPOSITORY, defect=False)

        monkeypatch.setattr(
            cli_module,
            "_open_merge_flow",
            lambda settings, runtime: SimpleNamespace(turns=flow.turns),
        )
        monkeypatch.setattr(sys, "stdin", StringIO(verdict_json))

        rpc_before = len(flow.rpc.requests)
        result = invoke(
            [
                *holds.cli_arguments(flow),
                "submit-review",
                "--project",
                "demo",
                "--issue",
                caller.issue_id,
                "--event",
                caller.event_id,
                "--candidate-sha",
                caller.candidate_sha,
                "--thread",
                caller.thread_id,
                "--generation",
                str(caller.generation),
                "--verdict",
                "-",
            ]
        )

        assert result.exit_code == 0, result.output
        payload = json.loads(result.stdout)
        assert payload["merger_turn"] == "merged"
        assert payload["event_id"] == emitted.event.event_id
        assert payload["issue_id"] == "ENG-9"
        # ``_open_merge_flow`` was replaced entirely for this test, but the
        # replacement still shares ``flow.rpc`` -- confirming the command
        # never reached it.
        assert len(flow.rpc.requests) == rpc_before

        row = flow.database.execute(
            "SELECT state FROM merge_settlements WHERE project_key = 'demo' "
            "AND event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()
        assert row is not None and row["state"] == "settled"
    finally:
        flow.close()
