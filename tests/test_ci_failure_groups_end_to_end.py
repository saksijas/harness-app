"""INFRA-384 S5: the end-to-end regression for grouped CI failure repair.

One scene per test, driven through production entry points over one real
``Database``:

* ``CiSettlementTick.tick_project`` collects and groups the post-merge
  failure and routes it (S1-S4);
* ``LeadCorrectionOutbox.fetch``/``acknowledge`` is the lead's intake;
* ``work_context`` (the service behind ``work-context --session``) is what
  the lead reads to choose work;
* ``PacketAdmission.admit`` (the Agent-tool gate) reserves a packet through
  the work graph's own ``dispatch_eligible`` proof;
* ``LeadChildTracker.child_started``/``child_completed`` (with the packet
  ledger wired, as the hooks wire it) start the child and settle its packet;
* ``SubagentPackets.accept`` is the lead's ``accept_packet``;
* ``MergerTurnService._close_bound_failure`` (the REWORK_READY admission
  step) authorizes the rework through ``LeadCorrectionOutbox.
  authorized_rework`` and binds it to the failure;
* ``ReviewService.complete_review`` merges it (the harness's submit).

Only the external edges are fakes: GitHub, git, the CI status port and
Linear (all from ``tests/integration/test_codex_merge_acceptance.py``),
plus the worktree's changed-path reader and the group checkout
materializer (:class:`_Checkouts`, a ``mkdir`` under ``tmp_path`` standing
in for ``scratch_worktrees.ensure_scratch_worktree``, which
``tests/integration/test_worktree_cleanup.py`` proves against real git).
INFRA-585 correction 9c01fce3: the tick plans each group packet with the
pre-minted identity of its correction's checkout and creates nothing;
the production ``GroupCheckoutProvisioner``, wired into the lead's packet
ledger as the Agent-tool gate wires it, creates the checkout at the
first reservation.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.coordinator_actions import ci_group_cap_work_ref
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.graph_lifecycle import (
    compute_worktree_identity,
    premint_worktree_identity,
)
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.lead_outbox import group_rework_packet_id
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    REWORK_READY,
    CandidateManifest,
)
from hermes_orchestrator.merger_turns import MergerTurnService
from hermes_orchestrator.model_tiers import load_model_tiers
from hermes_orchestrator.packet_admission import PacketAdmission
from hermes_orchestrator.scratch_worktrees import (
    GROUP_CHECKOUT_SOURCE,
    GroupCheckoutProvisioner,
    PreparedScratchCheckout,
    group_checkout_settled,
    record_scratch_checkout,
    scratch_checkout_nominated,
)
from hermes_orchestrator.subagent_packets import CHECKOUT_UNPROVISIONED, SubagentPackets
from hermes_orchestrator.work_context import work_context
from tests.integration.test_codex_merge_acceptance import (
    BASE,
    GOOD,
    NOW,
    Acceptance,
    merge_sha_for,
)
from tests.test_ci_failure_reconcile import (
    CAP_SESSION,
    FIRST_REPAIR_SHA,
    LINT_EVIDENCE,
    _materialize_rework_lane,
    _repair,
)
from tests.test_ci_failure_routing import (
    APP_FAILURE,
    DB_FAILURE,
    _corrections,
    _failure,
    _routing,
)
from tests.test_ci_settlement import (
    ScriptedStatusPort,
    acceptance,  # noqa: F401 - pytest fixture
)

TIERS = Path(__file__).parent.parent / "config" / "model-tiers.yaml"
SLOTS = 6
APP_TEST = "tests/test_app.py"
DB_TEST = "tests/test_db.py"
REWORK_SHA = "c" * 40
SECOND_REWORK_SHA = "d" * 40


class _Lead:
    """The Builder lead's side of the scene, over the production services."""

    def __init__(
        self, harness: Acceptance, tmp_path: Path, checkouts: Any = None
    ) -> None:
        self.harness = harness
        self.changed: dict[str, frozenset[str]] = {}
        self.packets = SubagentPackets(
            harness.database,
            events=harness.events,
            now=lambda: NOW,
            changed_paths=lambda worktree: self.changed.get(worktree, frozenset()),
            # The production identity seam, explicitly (conftest's autouse
            # ``_text_identity_seam`` patches the default), so the
            # reservation proves a group checkout's REAL identity.
            worktree_identity=(
                None if checkouts is None else compute_worktree_identity
            ),
        )
        if checkouts is not None:
            # INFRA-585 correction 9c01fce3: as ``cli``'s gate wires it.
            self.packets.checkout_provisioner = GroupCheckoutProvisioner(
                harness.database,
                checkouts,
                scratch_root=lambda _project_key: checkouts.root,
            )
        freeze = tmp_path / "freeze"
        freeze.mkdir(exist_ok=True)
        self.admission = PacketAdmission(
            harness.database,
            packets=self.packets,
            tiers=load_model_tiers(TIERS),
            freeze_dir=freeze,
            now=lambda: NOW,
            slot_limit=lambda _project: SLOTS,
        )
        self.children = LeadChildTracker(
            harness.database,
            control=ControlOperations(
                harness.database, events=harness.events, now=lambda: NOW
            ),
            now=lambda: NOW,
            events=harness.events,
            packets=self.packets,
            slot_limit=lambda _project: SLOTS,
        )

    def intake(self, correction_id: str) -> dict[str, Any]:
        outbox = self.harness.service._lead
        document = outbox.fetch(correction_id)
        acknowledged = outbox.acknowledge(
            correction_id,
            observed_count=document["declared_count"],
            payload_sha256=document["payload_sha256"],
        )
        assert acknowledged.state == "acknowledged"
        return document

    def context(self) -> dict[str, Any]:
        context = work_context(
            self.harness.database, CAP_SESSION, slot_limits=lambda _p: SLOTS
        )
        assert context is not None
        return context

    def start(self, packet_id: str, tool_use_id: str) -> Any:
        return self.admission.admit(
            session_id=CAP_SESSION,
            packet_id=packet_id,
            model="sonnet",
            effort="medium",
            tool_use_id=tool_use_id,
        )

    def run_child(self, packet_id: str, tool_use_id: str, child_id: str) -> None:
        """The child starts, edits only its group's test module, stops, and
        the lead accepts its packet."""

        assert self.children.child_started(
            CAP_SESSION, child_id, spawn_tool_use_id=tool_use_id
        )
        packet = self.packets.get(packet_id)
        worktree = str(packet.worktree)
        for path in packet.allowed_files:
            target = Path(worktree) / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"# fixed by {packet_id}\n", encoding="utf-8")
        # changed_paths is ``git status`` of the lane: only this child's
        # uncommitted edits.
        self.changed[worktree] = frozenset(packet.allowed_files)
        self.children.child_completed(CAP_SESSION, child_id)
        assert self.packets.get(packet_id).state == "returned"
        accepted = self.packets.accept(
            packet_id, evidence={"red_green": f"{packet.red_test} green"}
        )
        assert accepted.state == "accepted"
        # The lead commits the accepted fix, so the lane is clean again
        # before the next packet on it starts.
        self.changed[worktree] = frozenset()


class _Checkouts:
    """The reservation's group checkout materializer, over a tmp scratch
    root (INFRA-585 correction 9c01fce3: the tick creates nothing).

    ``prepare`` (the git half) creates the checkout directory and records
    every call; ``fail`` makes the next calls raise, as a git failure
    would, before anything is created. ``record`` (the nomination half)
    journals the production nomination; ``materialized`` is the
    production reuse check."""

    def __init__(self, root: Path, database: Any) -> None:
        self.root = root
        self.database = database
        self.calls: list[Any] = []
        self.recorded: list[Any] = []
        self.fail = False

    def prepare(self, checkout: Any) -> Any:
        self.calls.append(checkout)
        if self.fail:
            raise OSError("git worktree add failed")
        assert checkout.path.parent == self.root
        checkout.path.mkdir(parents=True, exist_ok=True)
        return checkout.path

    def materialized(self, checkout: Any) -> bool:
        # The production ``GroupCheckoutMaterializer.materialized``.
        return checkout.path.is_dir() and scratch_checkout_nominated(
            self.database, checkout.path, source=GROUP_CHECKOUT_SOURCE
        )

    def record(self, checkout: Any, prepared: Any) -> None:
        assert prepared == checkout.path
        self.recorded.append(checkout)
        record_scratch_checkout(
            self.database,
            PreparedScratchCheckout(
                path=checkout.path,
                branch=checkout.branch,
                head_sha="0" * 40,
                created_branch=True,
                reused=False,
                recovered=False,
                conflict=None,
            ),
            project_key=checkout.project_key,
            issue_id=checkout.issue_id,
            source=GROUP_CHECKOUT_SOURCE,
            details={"correction_id": checkout.correction_id},
        )


def _materialize_group_lane(harness: Acceptance, lead: Any) -> None:
    """:func:`_materialize_rework_lane`, with the planner back on the
    production identity seam, so a group packet is pre-minted (the lane
    fixture's text double would never be proven at reservation). The
    identity is passed explicitly: ``tests/conftest.py``'s autouse
    ``_text_identity_seam`` patches the module-level default."""

    _materialize_rework_lane(harness, lead)
    lead._worktree_identity = compute_worktree_identity


def _groups(harness: Acceptance, merge_sha: str) -> list[dict[str, Any]]:
    return list(harness.window.failure_groups("demo", merge_sha))


def _rework_manifest(harness: Acceptance, sha: str) -> CandidateManifest:
    """The Builder's integrated REWORK_READY candidate; its event id is the
    one the harness's next submit mints."""

    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=f"evt-{harness._events + 1}",
        status=REWORK_READY,
        candidate_sha=sha,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=(APP_TEST, DB_TEST),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )


def _admit_rework(harness: Acceptance, manifest: CandidateManifest) -> None:
    """``MergerTurnService._close_bound_failure``, the REWORK_READY
    admission step, bound to the harness's window and lead outbox."""

    turns = SimpleNamespace(_window=harness.window, _lead=harness.service._lead)
    MethodType(MergerTurnService._close_bound_failure, turns)("demo", manifest)


def _count(harness: Acceptance, sql: str, *params: Any) -> int:
    return int(harness.database.scalar(sql, params))


async def _two_group_failure(
    harness: Acceptance, checkouts: _Checkouts | None = None
) -> tuple[CiSettlementTick, Any, str, str, list[str]]:
    """ENG-9 merges; CircleCI fails two independent root causes (the app
    and the db test modules). The tick groups them, routes them to the
    Builder as ONE correction and plans one rework packet per group in
    the correction's ONE isolated checkout (INFRA-585), which it does NOT
    create (correction 9c01fce3): both packets carry its pre-minted
    identity."""

    checkouts = checkouts or _Checkouts(harness.root / "scratch", harness.database)
    tick, delivery, lead = _routing(
        harness, coordinated=True, scratch_root=checkouts.root
    )
    merged = await harness.submit("ENG-9", sha=GOOD)
    origin = merged.merge_sha
    _materialize_group_lane(harness, lead)
    harness.ci.results[origin] = _failure(APP_FAILURE, DB_FAILURE)

    report = await tick.tick_project("demo")

    assert report.failed == (origin,)
    assert report.builder_routes == (origin,)
    assert report.delivered_repairs == () and delivery.dispatched == []
    groups = _groups(harness, origin)
    assert [group["failure_signature"]["test_module"] for group in groups] == [
        APP_TEST,
        DB_TEST,
    ]
    assert [group["reproduction"] for group in groups] == [
        f"python -m pytest {APP_TEST}",
        f"python -m pytest {DB_TEST}",
    ]
    keys = [str(group["group_key"]) for group in groups]
    assert len(set(keys)) == 2
    [row] = _corrections(harness)
    assert row["source"] == "ci_failure"
    correction_id = str(row["correction_id"])
    packet_ids = [group_rework_packet_id(correction_id, key) for key in keys]
    rows = _packet_rows(harness)
    assert [packet_id for packet_id, _, _ in rows] == packet_ids
    assert report.group_checkout_refusals == ()
    # INFRA-585: both groups share the correction's one checkout path,
    # off the lane. Correction 9c01fce3: nothing exists there yet, no git
    # work ran and nothing is nominated; both packets carry the identity
    # the checkout WILL have.
    lane = str(
        harness.database.scalar(
            "SELECT path FROM worktree_leases WHERE issue_id = 'ENG-9' "
            "AND state = 'active'"
        )
    )
    checkout = lead.group_checkout(lead.get(correction_id), keys[0])
    path = str(checkout.path.resolve())
    assert {worktree for _, worktree, _ in rows} == {path}
    assert lane != path
    assert checkout.name == f"ENG-9-rework-{correction_id[:8]}"
    assert checkout.branch == f"feature/eng-9-rework-{correction_id[:8]}"
    assert checkout.start_point == "feature/eng-9"
    assert {identity for _, _, identity in rows} == {
        premint_worktree_identity("demo", path)
    }
    assert checkouts.calls == []
    assert not checkout.path.exists()
    assert _nominations(harness, checkout.path) == 0
    return tick, delivery, origin, correction_id, packet_ids


@pytest.mark.asyncio
async def test_two_ci_failure_groups_rework_through_graph_admission_to_green(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    tick, delivery, origin, correction_id, packet_ids = await _two_group_failure(
        acceptance, checkouts
    )
    lead = _Lead(acceptance, tmp_path, checkouts)

    # Before intake, work-context lists the pending correction with both
    # group packets as graph-visible, dispatch-eligible work.
    [entry] = lead.context()["pending_corrections"]
    assert entry["correction_id"] == correction_id
    views = {view["packet_id"]: view for view in entry["rework_packets"]}
    assert set(views) == set(packet_ids)
    assert all(view["dispatch_eligible"] for view in views.values())

    # The lead's intake confirms both group packets by count and digest.
    document = lead.intake(correction_id)
    assert document["declared_count"] == 2
    assert [p["reproduction"] for p in document["packets"]] == [
        f"python -m pytest {APP_TEST}",
        f"python -m pytest {DB_TEST}",
    ]

    # Duplicate notification: a replayed tick routes nothing and plans no
    # second correction or packet.
    replay = await tick.tick_project("demo")
    assert replay.builder_routes == () and replay.delivered_repairs == ()
    assert len(_corrections(acceptance)) == 1
    assert _count(acceptance, "SELECT COUNT(*) FROM subagent_packets") == 2

    # Each group's packet starts through PacketAdmission and completes, in
    # the correction's one isolated checkout, one after the other
    # (test_group_packets_serialize_on_the_correction_checkout below).
    for index, packet_id in enumerate(packet_ids):
        decision = lead.start(packet_id, f"tool-use-group-{index}")
        assert decision.allowed, decision.reason
        assert decision.bound_node_id == "issue:ENG-9"
        assert active_workers(acceptance.database, project_key="demo").count == 1
        lead.run_child(packet_id, f"tool-use-group-{index}", f"child-group-{index}")
        assert active_workers(acceptance.database, project_key="demo").count == 0

    # One integrated rework candidate carries both groups' fixes. Its
    # REWORK_READY admission binds it to the failure; it merges.
    rework = _rework_manifest(acceptance, REWORK_SHA)
    _admit_rework(acceptance, rework)
    corrected = json.loads(
        str(
            acceptance.database.scalar(
                "SELECT correction_json FROM ci_merge_ledger WHERE merge_sha = ?",
                (origin,),
            )
        )
    )
    assert corrected["correction_id"] == correction_id
    assert corrected["rework_sha"] == REWORK_SHA
    assert corrected["event_id"] == rework.event_id
    merged = await acceptance.submit("ENG-9", sha=REWORK_SHA, pr_number=15)
    assert merged.state == "merged"
    rework_merge = merge_sha_for(REWORK_SHA)

    # Exact-head CI on the rework merge is green for both groups.
    acceptance.ci.results[rework_merge] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    green = await tick.tick_project("demo")
    assert green.resolved == (rework_merge,)
    assert green.failed == () and green.builder_routes == ()
    assert green.coordinator_holds == () and green.delivered_repairs == ()

    states = dict(
        acceptance.database.execute(
            "SELECT merge_sha, state FROM ci_merge_ledger"
        ).fetchall()
    )
    assert states == {origin: "corrected", rework_merge: "resolved"}
    assert [
        str(r["state"])
        for r in acceptance.database.execute(
            "SELECT state FROM subagent_packets ORDER BY rowid"
        ).fetchall()
    ] == ["accepted", "accepted"]
    assert acceptance.window.surviving_repair_counts("demo", rework_merge) == {}
    # No escalation anywhere: no Coordinator decision, no Merger repair.
    assert _count(acceptance, "SELECT COUNT(*) FROM operator_decisions") == 0
    assert delivery.dispatched == []
    assert (
        _count(
            acceptance,
            "SELECT COUNT(*) FROM events WHERE event_type LIKE 'ci_failure_groups.%'",
        )
        == 0
    )


@pytest.mark.asyncio
async def test_group_packets_serialize_on_the_correction_checkout(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """INFRA-585 (competing): both group packets live in the correction's
    one checkout, so graph admission lets one run at a time there: while
    the first group's child holds its reservation, the second is refused
    with zero writes and stays planned; once the first is accepted, the
    second starts in the same checkout."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    _tick, _delivery, _origin, correction_id, packet_ids = await _two_group_failure(
        acceptance, checkouts
    )
    lead = _Lead(acceptance, tmp_path, checkouts)
    lead.intake(correction_id)

    first = lead.start(packet_ids[0], "tool-use-serial-0")
    assert first.allowed, first.reason
    assert lead.children.child_started(
        CAP_SESSION, "child-serial-0", spawn_tool_use_id="tool-use-serial-0"
    )
    reserved_events = (
        "SELECT COUNT(*) FROM events WHERE event_type = "
        "'subagent_packet.reserved' AND aggregate_id = ?"
    )
    second = lead.start(packet_ids[1], "tool-use-serial-1")
    assert not second.allowed
    assert lead.packets.get(packet_ids[1]).state == "planned"
    assert _count(acceptance, reserved_events, packet_ids[1]) == 0
    assert active_workers(acceptance.database, project_key="demo").count == 1

    lead.children.child_completed(CAP_SESSION, "child-serial-0")
    lead.packets.accept(packet_ids[0], evidence={"red_green": "green"})
    again = lead.start(packet_ids[1], "tool-use-serial-2")
    assert again.allowed, again.reason
    assert lead.packets.get(packet_ids[1]).worktree == lead.packets.get(
        packet_ids[0]
    ).worktree


@pytest.mark.asyncio
async def test_the_first_reservation_creates_the_one_correction_checkout(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """INFRA-585 correction 9c01fce3 packet 4: a tick with two owed groups
    creates no worktree (``_two_group_failure``); the first reservation
    creates exactly one, nominated once, whose computed identity is the
    packets' pre-minted one; the second group's packet reuses it with no
    git work."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    _tick, _delivery, _origin, correction_id, packet_ids = await _two_group_failure(
        acceptance, checkouts
    )
    lead = _Lead(acceptance, tmp_path, checkouts)
    lead.intake(correction_id)
    planned = lead.packets.get(packet_ids[0])

    first = lead.start(packet_ids[0], "tool-use-lazy-0")

    assert first.allowed, first.reason
    [created] = checkouts.calls
    assert str(created.path.resolve()) == planned.worktree
    assert created.path.is_dir()
    assert _nominations(acceptance, created.path) == 1
    assert compute_worktree_identity(planned.worktree) == planned.worktree_identity
    assert (
        _count(
            acceptance,
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'subagent_packet.identity_reseeded'",
        )
        == 1
    )
    lead.run_child(packet_ids[0], "tool-use-lazy-0", "child-lazy-0")

    second = lead.start(packet_ids[1], "tool-use-lazy-1")

    assert second.allowed, second.reason
    assert len(checkouts.calls) == 1
    assert _nominations(acceptance, created.path) == 1
    assert lead.packets.get(packet_ids[1]).worktree == planned.worktree


@pytest.mark.asyncio
async def test_a_reservation_after_the_sweep_removed_the_checkout_recreates_it(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """The race the eager tick had: the cleanup sweep removed the
    correction's checkout between two group packets. The second
    reservation recreates it at the SAME path, the marker is re-seeded
    from the still-planned packet's durable identity, and the proof
    passes."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    _tick, _delivery, _origin, correction_id, packet_ids = await _two_group_failure(
        acceptance, checkouts
    )
    lead = _Lead(acceptance, tmp_path, checkouts)
    lead.intake(correction_id)
    first = lead.start(packet_ids[0], "tool-use-swept-0")
    assert first.allowed, first.reason
    lead.run_child(packet_ids[0], "tool-use-swept-0", "child-swept-0")
    [created] = checkouts.calls
    shutil.rmtree(created.path)

    again = lead.start(packet_ids[1], "tool-use-swept-1")

    assert again.allowed, again.reason
    assert [call.path for call in checkouts.calls] == [created.path, created.path]
    assert created.path.is_dir()
    packet = lead.packets.get(packet_ids[1])
    assert packet.state == "reserved"
    assert packet.worktree == str(created.path.resolve())
    assert compute_worktree_identity(packet.worktree) == packet.worktree_identity


@pytest.mark.asyncio
async def test_a_checkout_that_cannot_be_created_refuses_the_reservation_typed(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """The git half fails at reservation: the admission refuses typed
    (``checkout_unprovisioned``), the packet stays planned with zero
    packet writes, and the next reservation creates the checkout."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    _tick, _delivery, _origin, correction_id, packet_ids = await _two_group_failure(
        acceptance, checkouts
    )
    lead = _Lead(acceptance, tmp_path, checkouts)
    lead.intake(correction_id)
    checkouts.fail = True
    before = _packet_rows(acceptance)
    reserved_events = (
        "SELECT COUNT(*) FROM events WHERE event_type = "
        "'subagent_packet.reserved' AND aggregate_id = ?"
    )

    refused = lead.start(packet_ids[0], "tool-use-fail-0")

    assert not refused.allowed
    assert CHECKOUT_UNPROVISIONED in str(refused.reason)
    assert lead.packets.get(packet_ids[0]).state == "planned"
    assert _packet_rows(acceptance) == before
    assert _count(acceptance, reserved_events, packet_ids[0]) == 0
    assert not checkouts.root.exists()

    checkouts.fail = False
    retried = lead.start(packet_ids[0], "tool-use-fail-1")

    assert retried.allowed, retried.reason
    assert len(checkouts.calls) == 2
    assert lead.packets.get(packet_ids[0]).state == "reserved"


@pytest.mark.asyncio
async def test_a_group_that_survives_two_reworks_through_admission_escalates(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """The cap through REAL rework admission: the app group fails the
    origin merge (Merger repair), fails the repair (routed to the Builder),
    the Builder's packet runs through PacketAdmission and its rework is
    bound by the REWORK_READY admission step and merges, and the same
    group fails a second time. Count 2: held for the Coordinator."""

    tick, delivery, _lead_outbox = _routing(acceptance, coordinated=True)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    origin = merged.merge_sha
    _materialize_rework_lane(acceptance, _lead_outbox)
    acceptance.ci.results[origin] = _failure(APP_FAILURE)
    first = await tick.tick_project("demo")
    assert first.delivered_repairs == (origin,)
    [group] = _groups(acceptance, origin)
    key = str(group["group_key"])

    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=origin,
        corrective=_repair(FIRST_REPAIR_SHA, pr_number=97, candidate_sha="7" * 40),
    )
    acceptance.ci.results[FIRST_REPAIR_SHA] = _failure(APP_FAILURE)
    routed = await tick.tick_project("demo")
    assert routed.builder_routes == (FIRST_REPAIR_SHA,)
    [row] = _corrections(acceptance)
    correction_id = str(row["correction_id"])
    [packet_id] = [
        str(r["packet_id"])
        for r in acceptance.database.execute(
            "SELECT packet_id FROM subagent_packets"
        ).fetchall()
    ]

    lead = _Lead(acceptance, tmp_path)
    document = lead.intake(correction_id)
    assert document["packets"][0]["required_correction"].startswith(
        f"Reassess the root cause: failure group {key} failed again after 1"
    )
    decision = lead.start(packet_id, "tool-use-cap")
    assert decision.allowed, decision.reason
    lead.run_child(packet_id, "tool-use-cap", "child-cap")

    rework = _rework_manifest(acceptance, SECOND_REWORK_SHA)
    _admit_rework(acceptance, rework)
    reworked = await acceptance.submit("ENG-9", sha=SECOND_REWORK_SHA, pr_number=16)
    assert reworked.state == "merged"
    rework_merge = merge_sha_for(SECOND_REWORK_SHA)
    acceptance.ci.results[rework_merge] = _failure(APP_FAILURE)

    held = await tick.tick_project("demo")

    assert acceptance.window.surviving_repair_counts("demo", rework_merge) == {key: 2}
    [(held_sha, state, decision_id)] = held.coordinator_holds
    assert (held_sha, state) == (rework_merge, "filed")
    assert held.builder_routes == () and held.delivered_repairs == ()
    assert rework_merge not in delivery.dispatched
    filed = acceptance.database.execute(
        "SELECT category, status, issue_id, requesting_role, paused_scope "
        "FROM operator_decisions WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert filed is not None
    assert tuple(filed) == (
        "coordinator_action",
        "pending",
        "ENG-9",
        "merger",
        ci_group_cap_work_ref(rework_merge),
    )
    # No second correction was minted for the capped failure.
    assert len(_corrections(acceptance)) == 1


def _packet_rows(harness: Acceptance) -> list[tuple[str, str, str]]:
    return [
        (str(r["packet_id"]), str(r["worktree"]), str(r["worktree_identity"]))
        for r in harness.database.execute(
            "SELECT packet_id, worktree, worktree_identity FROM subagent_packets "
            "ORDER BY rowid"
        ).fetchall()
    ]


def _event_total(harness: Acceptance) -> int:
    return _count(harness, "SELECT COUNT(*) FROM events")


@pytest.mark.asyncio
async def test_a_replayed_tick_reuses_each_group_checkout_with_zero_writes(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    tick, _delivery, _origin, correction_id, packet_ids = await _two_group_failure(
        acceptance, checkouts
    )
    before = _packet_rows(acceptance)
    events = _event_total(acceptance)
    calls = len(checkouts.calls)

    replay = await tick.tick_project("demo")

    assert replay.group_packets_planned == ()
    assert replay.group_checkout_refusals == ()
    assert _packet_rows(acceptance) == before
    assert _event_total(acceptance) == events
    # Nothing is owed, so no checkout is touched again.
    assert len(checkouts.calls) == calls
    # The packet brief names the isolated checkout and the cherry-pick.
    for packet_id, (_, worktree, _) in zip(packet_ids, before, strict=True):
        note = str(lead_note(acceptance, packet_id))
        assert f"isolated checkout {worktree}" in note
        assert "the lead cherry-picks that commit onto feature/eng-9" in note
    assert correction_id in packet_ids[0]


def lead_note(harness: Acceptance, packet_id: str) -> str:
    return str(
        harness.database.scalar(
            "SELECT resource_note FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        )
    )


@pytest.mark.asyncio
async def test_a_lane_without_a_branch_refuses_the_group_base_typed(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """The group checkout starts from the lane branch or not at all: a
    lane that names no branch is a typed ``rework_group_base_missing``
    refusal, never a checkout off the integration branch."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    tick, _delivery, lead = _routing(acceptance, scratch_root=checkouts.root)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    _materialize_rework_lane(acceptance, lead)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET branch = '' "
            "WHERE issue_id = 'ENG-9' AND state = 'active'"
        )
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)

    report = await tick.tick_project("demo")

    [row] = _corrections(acceptance)
    correction_id = str(row["correction_id"])
    keys = [str(g["group_key"]) for g in _groups(acceptance, merged.merge_sha)]
    assert report.group_checkout_refusals == tuple(
        (correction_id, key, "rework_group_base_missing") for key in keys
    )
    assert checkouts.calls == [] and _packet_rows(acceptance) == []


@pytest.mark.asyncio
async def test_a_correction_without_a_lane_is_skipped_by_the_group_step(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """No live lane lease: the ordinary rework refusal holds, so the group
    step owes nothing -- no checkout, no packet, no group refusal."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    tick, _delivery, lead = _routing(acceptance, scratch_root=checkouts.root)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    _materialize_rework_lane(acceptance, lead)
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' "
            "WHERE issue_id = 'ENG-9' AND state = 'active'"
        )
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)

    report = await tick.tick_project("demo")

    assert report.builder_routes == (merged.merge_sha,)
    assert report.group_checkout_refusals == ()
    assert report.group_packets_planned == ()
    assert checkouts.calls == [] and _packet_rows(acceptance) == []


@pytest.mark.asyncio
async def test_a_single_group_correction_stays_on_the_lane_with_checkouts_wired(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """A one-group Builder correction (a group that survived one Merger
    repair) is still exactly one continuation packet on the issue lane:
    no scratch checkout is materialized for it."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    tick, _delivery, lead = _routing(
        acceptance, coordinated=True, scratch_root=checkouts.root
    )
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    origin = merged.merge_sha
    _materialize_rework_lane(acceptance, lead)
    acceptance.ci.results[origin] = _failure(APP_FAILURE)
    await tick.tick_project("demo")
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=origin,
        corrective=_repair(FIRST_REPAIR_SHA, pr_number=97, candidate_sha="7" * 40),
    )
    acceptance.ci.results[FIRST_REPAIR_SHA] = _failure(APP_FAILURE)

    routed = await tick.tick_project("demo")

    assert routed.builder_routes == (FIRST_REPAIR_SHA,)
    assert routed.group_packets_planned == ()
    assert routed.group_checkout_refusals == ()
    [row] = _corrections(acceptance)
    lane = str(
        acceptance.database.scalar(
            "SELECT path FROM worktree_leases WHERE issue_id = 'ENG-9' "
            "AND state = 'active'"
        )
    )
    assert [(p, w) for p, w, _ in _packet_rows(acceptance)] == [
        (f"rework:{row['correction_id']}", lane)
    ]
    assert checkouts.calls == []


@pytest.mark.asyncio
async def test_a_late_group_is_planned_in_the_correction_checkout(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """A late authority failure adds a group to the delivered correction.
    INFRA-585: it is planned in the correction's checkout path, by the
    late merge's own transaction, with the same pre-minted identity as
    its siblings and no git work (correction 9c01fce3)."""

    checkouts = _Checkouts(acceptance.root / "scratch", acceptance.database)
    tick, _delivery, lead = _routing(acceptance, scratch_root=checkouts.root)
    github = ScriptedStatusPort()
    authorities = ("circleci", "github_actions")
    acceptance.window._github_status = github
    acceptance.window._ci_policy = lambda _project_key: authorities
    acceptance.service.ci_policy = lambda _project_key: authorities
    tick._ci_policy = lambda _project_key: authorities
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    _materialize_group_lane(acceptance, lead)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    routed = await tick.tick_project("demo")
    [row] = _corrections(acceptance)
    correction_id = str(row["correction_id"])
    # The delivery's own transaction plans both group packets (no
    # nomination gate since correction 9c01fce3); the group step owes none.
    assert routed.group_packets_planned == ()
    assert len(_packet_rows(acceptance)) == 2

    github.results[merged.merge_sha] = CiCheck(
        outcome="failure", reason="check Lint failure", evidence=(LINT_EVIDENCE,)
    )
    late = await tick.tick_project("demo")

    assert late.late_failures == (merged.merge_sha,)
    late_key = str(_groups(acceptance, merged.merge_sha)[2]["group_key"])
    # The late merge's own transaction plans the packet; the group step
    # owes nothing.
    assert late.group_packets_planned == ()
    assert late.group_checkout_refusals == ()
    rows = _packet_rows(acceptance)
    assert [packet_id for packet_id, _, _ in rows][-1] == group_rework_packet_id(
        correction_id, late_key
    )
    checkout = lead.group_checkout(lead.get(correction_id), late_key)
    path = str(checkout.path.resolve())
    assert {worktree for _, worktree, _ in rows} == {path}
    assert {identity for _, _, identity in rows} == {
        premint_worktree_identity("demo", path)
    }
    assert checkouts.calls == [] and not checkout.path.exists()


# -- INFRA-384 correction 804a4112: every checkout conflict names its
# clearing command. INFRA-585 correction 9c01fce3: the conflict is met at
# reservation, where the checkout is created. Real git, the real
# materializer and provisioner, and the real CLI handlers.


def _git_env(root: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(root),
        "GIT_CONFIG_GLOBAL": str(root / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }


class _RealCheckouts:
    """The production ``GroupCheckoutMaterializer`` over a real repository
    whose ``feature/eng-9`` is the lane branch, recording what each
    ``prepare`` found."""

    def __init__(self, harness: Acceptance) -> None:
        from hermes_orchestrator.config import ProjectConfig
        from hermes_orchestrator.git import SubprocessGitRunner, WorktreeGit
        from hermes_orchestrator.scratch_worktrees import GroupCheckoutMaterializer

        root = harness.root / "git"
        root.mkdir()
        self.env = _git_env(root)
        origin = root / "origin.git"
        origin.mkdir()
        self.run("init", "--bare", cwd=origin)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.run("init", "-b", "main", cwd=self.repo)
        self.run("remote", "add", "origin", str(origin), cwd=self.repo)
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self.run("add", "-A", cwd=self.repo)
        self.run("commit", "-m", "initial", cwd=self.repo)
        self.run("push", "origin", "main", cwd=self.repo)
        self.run("branch", "feature/eng-9", cwd=self.repo)
        self.project = ProjectConfig(
            linear_team="ENG",
            project_key="demo",
            repo_path=self.repo,
            worktree_root=root / "Work/harness/worktrees",
            integration_branch="main",
            github_repo="owner/demo",
        )
        self.root = self.project.scratch_worktree_root
        self.git = WorktreeGit(runner=SubprocessGitRunner(env=self.env))
        self.state_dir = root / "state"
        self.real = GroupCheckoutMaterializer(
            harness.database,
            self.git,
            {"demo": self.project},
            state_dir=self.state_dir,
        )
        self.prepared: list[Any] = []

    def run(self, *args: str, cwd: Path) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def prepare(self, checkout: Any) -> Any:
        prepared = self.real.prepare(checkout)
        self.prepared.append(prepared)
        return prepared

    def record(self, checkout: Any, prepared: Any) -> Any:
        return self.real.record(checkout, prepared)

    def materialized(self, checkout: Any) -> bool:
        return self.real.materialized(checkout)


def _plant(cause: str, checkouts: _RealCheckouts, checkout: Any) -> None:
    """Leave ``cause`` at (or, for a held branch, next to) ``checkout``."""

    from hermes_orchestrator.cli import _scratch_worktree_add, _scratch_worktree_path

    repo, path, branch = checkouts.repo, checkout.path, checkout.branch
    if cause == "unregistered directory":
        path.mkdir(parents=True)
        (path / "leftover.txt").write_text("partial\n", encoding="utf-8")
    elif cause == "wrong branch":
        checkouts.run(
            "worktree", "add", "-b", "other/branch", str(path), "main", cwd=repo
        )
    elif cause == "dirty checkout":
        checkouts.run(
            "worktree", "add", "-b", branch, str(path), "feature/eng-9", cwd=repo
        )
        (path / "uncommitted.txt").write_text("x\n", encoding="utf-8")
    else:
        # Another scratch checkout, made through the supported command,
        # holds the group's branch; its work is pushed.
        holder = _scratch_worktree_path(checkouts.project, "holder")
        args = SimpleNamespace(
            project="demo",
            name="holder",
            branch=branch,
            start_point="feature/eng-9",
            issue_id="ENG-9",
            json=False,
            scratch_worktree_action="add",
        )
        runtime = SimpleNamespace(database=checkouts.real._database)
        assert (
            _scratch_worktree_add(
                args, checkouts.project, path=holder, git=checkouts.git,
                runtime=runtime,
            )
            == 0
        )
        checkouts.run("push", "origin", branch, cwd=holder)


def _run_named_command(
    detail: str, checkouts: _RealCheckouts, harness: Acceptance
) -> str:
    """Run the first command ``detail`` names through its real entry
    point: the CLI handler for a harness command, a shell for git."""

    from hermes_orchestrator import command_names
    from hermes_orchestrator.cli import (
        _scratch_worktree_path,
        _scratch_worktree_remove,
    )
    from hermes_orchestrator.processes import ProcessRegistry
    from hermes_orchestrator.worktrees import WorktreeCustodian, WorktreeLeases

    match = re.search(r"`([^`]+)`", detail)
    assert match is not None, detail
    command = match.group(1)
    words = shlex.split(command)
    if words[0] != command_names.CLI_LAUNCHER:
        subprocess.run(
            command, shell=True, env=checkouts.env, check=True, capture_output=True
        )
        return command
    assert words[1:5] == ["scratch-worktree", "remove", "--project", "demo"]
    assert words[5] == "--name"
    args = SimpleNamespace(
        project="demo", name=words[6], json=False, scratch_worktree_action="remove"
    )
    runtime = SimpleNamespace(
        database=harness.database,
        worktree_custodian=WorktreeCustodian(
            WorktreeLeases(harness.database, harness.events),
            ProcessRegistry(harness.database, harness.events),
            checkouts.git,
        ),
    )
    assert (
        _scratch_worktree_remove(
            args,
            checkouts.project,
            path=_scratch_worktree_path(checkouts.project, args.name),
            git=checkouts.git,
            settings=SimpleNamespace(state_dir=checkouts.state_dir, projects={}),
            runtime=runtime,
        )
        == 0
    )
    return command


async def _planned_failure(
    harness: Acceptance, tmp_path: Path, *, coordinated: bool = False
) -> tuple[_RealCheckouts, Any, _Lead, str, list[str], Any]:
    """ENG-9 fails two groups; the tick plans both group packets in the
    correction's one checkout path and creates nothing there. Answers the
    real checkouts, the outbox, the lead (its ledger wired with the
    production provisioner over the real materializer), the correction,
    its group packet ids and the checkout."""

    checkouts = _RealCheckouts(harness)
    tick, _delivery, outbox = _routing(
        harness, coordinated=coordinated, scratch_root=checkouts.root
    )
    merged = await harness.submit("ENG-9", sha=GOOD)
    _materialize_group_lane(harness, outbox)
    harness.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    report = await tick.tick_project("demo")
    assert report.group_checkout_refusals == ()
    [row] = _corrections(harness)
    correction_id = str(row["correction_id"])
    keys = [str(g["group_key"]) for g in _groups(harness, merged.merge_sha)]
    packet_ids = [group_rework_packet_id(correction_id, key) for key in keys]
    assert [packet_id for packet_id, _, _ in _packet_rows(harness)] == packet_ids
    checkout = outbox.group_checkout(outbox.get(correction_id), keys[0])
    sibling = outbox.group_checkout(outbox.get(correction_id), keys[1])
    assert checkout.path == sibling.path
    assert not checkout.path.exists()
    assert checkouts.prepared == []
    lead = _Lead(harness, tmp_path, checkouts)
    lead.intake(correction_id)
    return checkouts, outbox, lead, correction_id, packet_ids, checkout


def _nominations(harness: Acceptance, path: Path) -> int:
    return _count(
        harness,
        "SELECT COUNT(*) FROM events WHERE event_type = "
        "'worktree.cleanup_candidate' AND aggregate_id = ?",
        str(path.resolve()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cause", "command_prefix"),
    [
        ("unregistered directory", "scratch-worktree remove"),
        ("wrong branch", "git -C"),
        ("dirty checkout", "git -C"),
        ("held branch", "scratch-worktree remove"),
    ],
)
async def test_each_group_checkout_conflict_names_a_command_that_clears_it(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
    cause: str,
    command_prefix: str,
) -> None:
    """Each conflict cause at the correction's checkout path refuses the
    group packet's reservation typed (``checkout_unprovisioned``, zero
    packet writes) with a reason (what the Agent-tool gate shows the
    lead) naming one command. Running that command through its real
    entry point lets the next reservation create or reuse the checkout,
    whose real git identity is the packet's pre-minted one."""

    checkouts, _outbox, lead, _correction_id, packet_ids, checkout = (
        await _planned_failure(acceptance, tmp_path)
    )
    _plant(cause, checkouts, checkout)
    before = _packet_rows(acceptance)

    refused = lead.start(packet_ids[0], "tool-use-conflict-0")

    assert not refused.allowed
    detail = str(refused.reason)
    assert CHECKOUT_UNPROVISIONED in detail
    assert cause in detail
    assert _packet_rows(acceptance) == before
    assert lead.packets.get(packet_ids[0]).state == "planned"

    command = _run_named_command(detail, checkouts, acceptance)
    assert command_prefix in command

    cleared = lead.start(packet_ids[0], "tool-use-conflict-1")

    assert cleared.allowed, cleared.reason
    assert checkouts.git.branch(checkout.path) == checkout.branch
    assert str(checkout.path.resolve()) in checkouts.git.worktree_list(checkouts.repo)
    packet = lead.packets.get(packet_ids[0])
    assert compute_worktree_identity(packet.worktree) == packet.worktree_identity


@pytest.mark.asyncio
async def test_a_stray_directory_is_never_written_to_by_planning_or_a_replay(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """A stray non-empty directory sits at the correction's checkout path.
    A replayed delivery of the same correction reaches the same planner:
    it writes nothing, and no identity marker is written into the stray
    directory (planning never reads the path). Its reservation refuses
    typed, so no packet runs there."""

    checkouts, outbox, lead, correction_id, packet_ids, checkout = (
        await _planned_failure(acceptance, tmp_path)
    )
    _plant("unregistered directory", checkouts, checkout)
    before = _packet_rows(acceptance)
    events = _event_total(acceptance)
    correction = outbox.get(correction_id)

    with acceptance.database.transaction() as connection:
        replayed = outbox.plan_rework_packets_in(connection, correction)

    assert [plan.packet_id for plan in replayed] == packet_ids
    assert all(plan.replayed for plan in replayed)
    assert _packet_rows(acceptance) == before
    assert _event_total(acceptance) == events
    assert sorted(p.name for p in checkout.path.iterdir()) == ["leftover.txt"]
    refused = lead.start(packet_ids[0], "tool-use-stray-0")
    assert not refused.allowed
    assert CHECKOUT_UNPROVISIONED in str(refused.reason)
    assert sorted(p.name for p in checkout.path.iterdir()) == ["leftover.txt"]


# -- INFRA-585: one checkout per correction, created at the first
# reservation (correction 9c01fce3). Real git and the real materializer.


@pytest.mark.asyncio
async def test_an_interrupted_correction_checkout_is_recovered_once_and_reused(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """An interrupted ``git worktree add`` left the correction's branch and
    an EMPTY directory at its path. The first reservation recovers it
    through ``prepare_scratch_checkout`` (one git pass, one nomination);
    the second group's reservation reuses it with no git work."""

    checkouts, _outbox, lead, correction_id, packet_ids, checkout = (
        await _planned_failure(acceptance, tmp_path)
    )
    assert checkout.name == f"ENG-9-rework-{correction_id[:8]}"
    assert checkout.branch == f"feature/eng-9-rework-{correction_id[:8]}"
    checkouts.run("branch", checkout.branch, "feature/eng-9", cwd=checkouts.repo)
    checkout.path.mkdir(parents=True)

    first = lead.start(packet_ids[0], "tool-use-recover-0")

    assert first.allowed, first.reason
    [prepared] = checkouts.prepared
    assert (prepared.recovered, prepared.conflict) == (True, None)
    assert checkouts.git.branch(checkout.path) == checkout.branch
    assert str(checkout.path.resolve()) in checkouts.git.worktree_list(checkouts.repo)
    assert _nominations(acceptance, checkout.path) == 1
    lead.run_child(packet_ids[0], "tool-use-recover-0", "child-recover-0")

    second = lead.start(packet_ids[1], "tool-use-recover-1")

    assert second.allowed, second.reason
    assert len(checkouts.prepared) == 1
    assert _nominations(acceptance, checkout.path) == 1


@pytest.mark.asyncio
async def test_a_reservation_after_git_removed_the_checkout_recreates_it_on_its_branch(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Real git: the sweep's ``git worktree remove`` (the branch is kept)
    between the two groups. The second reservation recreates the checkout
    at the same path on the same branch, and its fresh git marker is
    seeded with the packets' pre-minted identity."""

    checkouts, _outbox, lead, _correction_id, packet_ids, checkout = (
        await _planned_failure(acceptance, tmp_path)
    )
    first = lead.start(packet_ids[0], "tool-use-regit-0")
    assert first.allowed, first.reason
    lead.run_child(packet_ids[0], "tool-use-regit-0", "child-regit-0")
    checkouts.run(
        "worktree", "remove", "--force", str(checkout.path), cwd=checkouts.repo
    )
    assert not checkout.path.exists()

    second = lead.start(packet_ids[1], "tool-use-regit-1")

    assert second.allowed, second.reason
    assert checkouts.git.branch(checkout.path) == checkout.branch
    assert [item.created_branch for item in checkouts.prepared] == [True, False]
    packet = lead.packets.get(packet_ids[1])
    assert compute_worktree_identity(packet.worktree) == packet.worktree_identity
    assert packet.worktree_identity == premint_worktree_identity(
        "demo", packet.worktree
    )


@pytest.mark.asyncio
async def test_an_empty_directory_left_after_the_sweep_is_recovered_not_reserved(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Real git: the sweep removed the nominated checkout and a recreate
    was interrupted, leaving an EMPTY directory at the still-nominated
    path. The next reservation recovers it into a checkout on the group
    branch instead of reserving the bare directory."""

    checkouts, _outbox, lead, _correction_id, packet_ids, checkout = (
        await _planned_failure(acceptance, tmp_path)
    )
    first = lead.start(packet_ids[0], "tool-use-empty-0")
    assert first.allowed, first.reason
    lead.run_child(packet_ids[0], "tool-use-empty-0", "child-empty-0")
    checkouts.run(
        "worktree", "remove", "--force", str(checkout.path), cwd=checkouts.repo
    )
    checkout.path.mkdir()

    second = lead.start(packet_ids[1], "tool-use-empty-1")

    assert second.allowed, second.reason
    assert (checkout.path / ".git").exists()
    assert checkouts.git.branch(checkout.path) == checkout.branch
    assert [item.recovered for item in checkouts.prepared] == [False, True]


@pytest.mark.asyncio
async def test_a_resolved_correction_gets_no_checkout(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Stale: the correction resolved before its checkout was created. A
    reservation of its group packet refuses typed -- no git work, no
    nomination, nothing created."""

    checkouts, _outbox, lead, correction_id, packet_ids, checkout = (
        await _planned_failure(acceptance, tmp_path)
    )
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET state = 'resolved' WHERE correction_id = ?",
            (correction_id,),
        )

    stale = lead.start(packet_ids[0], "tool-use-stale-0")

    assert not stale.allowed
    assert CHECKOUT_UNPROVISIONED in str(stale.reason)
    assert checkouts.prepared == []
    assert not checkout.path.exists()
    assert _nominations(acceptance, checkout.path) == 0


@pytest.mark.asyncio
async def test_the_correction_checkout_is_settled_only_after_every_group(
    acceptance: Acceptance,  # noqa: F811
    tmp_path: Path,
) -> None:
    """Follow-on: the shared checkout is not reclaimable while any of its
    group packets is live -- only once the last one is accepted."""

    _checkouts, _outbox, lead, _correction_id, packet_ids, checkout = (
        await _planned_failure(acceptance, tmp_path, coordinated=True)
    )
    path = str(checkout.path.resolve())
    assert group_checkout_settled(acceptance.database, path) is None

    first = lead.start(packet_ids[0], "tool-use-follow-0")
    assert first.allowed, first.reason
    lead.run_child(packet_ids[0], "tool-use-follow-0", "child-follow-0")
    assert lead.packets.get(packet_ids[0]).state == "accepted"
    assert group_checkout_settled(acceptance.database, path) is None

    second = lead.start(packet_ids[1], "tool-use-follow-1")
    assert second.allowed, second.reason
    assert group_checkout_settled(acceptance.database, path) is None
    lead.run_child(packet_ids[1], "tool-use-follow-1", "child-follow-1")

    assert group_checkout_settled(acceptance.database, path) == "packet_accepted"
