"""Verify the periodic CI settlement tick (INFRA-249, Reviewer CI custody A2).

Builds on ``tests.integration.test_codex_merge_acceptance.Acceptance`` -- the
existing local composition of a real ``Database``, ``CiWindow``, and
``ReviewService`` -- exactly like ``tests/test_reviews.py`` does, plus a
fake ``CiRepairPort``/``CiRepairDeliveryPort`` pair here that records every
call so registration and delivery can be asserted precisely.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_settlement import CiSettlementReport, CiSettlementTick
from hermes_orchestrator.ci_window import CiWindow, LineageResolution
from hermes_orchestrator.circleci import CiCheck, CircleCiHistoryExhausted
from hermes_orchestrator.codex_merger import CodexMerger, StaleCiRepairClaim
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput
from hermes_orchestrator.github import (
    GitHubActionsClient,
    GitHubActionsStatusAdapter,
    GitHubError,
    GitHubResponse,
)
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.verdicts import CorrectionPacket
from hermes_orchestrator.worktrees import WorktreeLeases
from tests.integration.test_codex_merge_acceptance import (
    GOOD,
    NOW,
    PROJECTS,
    REPOSITORY,
    Acceptance,
)
from tests.test_reviews import _assign, _register_lease, _wire_terminal_outcomes


@pytest.fixture
def acceptance(tmp_path: Path) -> Any:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


@dataclass
class ScriptedStatusPort:
    """A CI status port scripted per merge sha with either a ``CiCheck``
    outcome or an exception to raise -- mirrors ``test_ci_window.py``'s
    own ``FakeStatusPort`` so a required authority's read error can be
    exercised at the ``CiSettlementTick`` level (INFRA-333)."""

    results: dict[str, CiCheck | Exception] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def check(self, project_slug: str, branch: str, merge_sha: str) -> CiCheck:
        self.calls.append(merge_sha)
        result = self.results.get(
            merge_sha, CiCheck(outcome="nonterminal", reason="no pipeline yet")
        )
        if isinstance(result, Exception):
            raise result
        return result


@dataclass
class ResumableStatusPort:
    """INFRA-333 correction 074bd1e4, required test (2): a CI status port
    scripted per merge sha, exactly like ``ScriptedStatusPort`` above, but
    that ALSO accepts (and records) the P4 ``start_page_token`` keyword --
    ``ScriptedStatusPort`` predates it and would raise ``TypeError`` the
    moment a stored continuation exists. Needed here to drive a real
    settlement boundary that resumes from a previously-persisted
    continuation through ``CiSettlementTick.tick_project`` itself."""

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


@dataclass
class InterleavingResumablePort:
    """A ``ResumableStatusPort`` whose check suspends the caller (to let
    another owner race ahead and advance the durable continuation) before
    returning its scripted, ALREADY-CLASSIFIED ``CiCheck`` -- mirrors
    ``test_ci_window.InterleavingPort`` for the P3 continuation-clear
    race, here with the P4 continuation keyword recorded too."""

    result: CiCheck
    before_return: Any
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
        self.before_return()
        return self.result


def _proven_merge(
    merge_sha: str,
    *,
    pr_number: int = 14,
    candidate_sha: str = GOOD,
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


@dataclass
class FakeRepairWake:
    """A minimal stand-in for ``codex_merger``'s durable repair-wake row --
    only the attributes ``CiSettlementTick`` itself reads, plus the
    binding fields the INFRA-249 correction's retire/transfer steps
    exercise."""

    project_key: str
    merge_sha: str
    repository: str
    pr_number: int
    candidate_branch: str
    candidate_sha: str
    packet: CorrectionPacket
    state: str = "pending"
    thread_id: str | None = None
    generation: int | None = None
    reason: str | None = None


@dataclass
class FakeCiRepairPort:
    """Records every registration and read call; idempotent on the exact
    ``(project_key, merge_sha)`` identity, matching ``CodexMerger.
    register_ci_repair``'s INSERT-OR-IGNORE contract. ``live_binding``
    names the project's current ready reviewer-channel binding for
    ``ready_binding``/``reopen_ci_repair_for_live_binding`` -- ``None``
    (the default) models no ready channel at all."""

    wakes: dict[tuple[str, str], FakeRepairWake] = field(default_factory=dict)
    register_calls: list[tuple[str, str]] = field(default_factory=list)
    live_binding: dict[str, tuple[str, int] | None] = field(default_factory=dict)
    reopen_calls: list[tuple[str, str]] = field(default_factory=list)
    retire_calls: list[tuple[str, str, str]] = field(default_factory=list)

    def register_ci_repair(
        self,
        project_key: str,
        *,
        merge_sha: str,
        repository: str,
        pr_number: int,
        candidate_branch: str,
        candidate_sha: str,
        packet: CorrectionPacket,
    ) -> FakeRepairWake:
        key = (project_key, merge_sha)
        self.register_calls.append(key)
        existing = self.wakes.get(key)
        if existing is not None:
            return existing
        wake = FakeRepairWake(
            project_key=project_key,
            merge_sha=merge_sha,
            repository=repository,
            pr_number=pr_number,
            candidate_branch=candidate_branch,
            candidate_sha=candidate_sha,
            packet=packet,
        )
        self.wakes[key] = wake
        return wake

    def pending_ci_repairs(self, project_key: str) -> tuple[FakeRepairWake, ...]:
        return tuple(
            wake
            for (project, _merge_sha), wake in self.wakes.items()
            if project == project_key and wake.state == "pending"
        )

    def delivered_ci_repairs(self, project_key: str) -> tuple[FakeRepairWake, ...]:
        return tuple(
            wake
            for (project, _merge_sha), wake in self.wakes.items()
            if project == project_key and wake.state == "delivered"
        )

    def ci_repair_wake(self, project_key: str, merge_sha: str) -> FakeRepairWake | None:
        return self.wakes.get((project_key, merge_sha))

    def ready_binding(self, project_key: str) -> tuple[str, int] | None:
        return self.live_binding.get(project_key)

    def reopen_ci_repair_for_live_binding(
        self,
        project_key: str,
        merge_sha: str,
        *,
        thread_id: str,
        generation: int,
    ) -> bool:
        wake = self.wakes.get((project_key, merge_sha))
        if wake is None or wake.state != "delivered":
            return False
        if (wake.thread_id, wake.generation) == (thread_id, generation):
            return False
        wake.state = "pending"
        wake.thread_id = None
        wake.generation = None
        self.reopen_calls.append((project_key, merge_sha))
        return True

    def retire_ci_repair(
        self, project_key: str, merge_sha: str, *, reason: str
    ) -> bool:
        wake = self.wakes.get((project_key, merge_sha))
        if wake is None or wake.state not in ("pending", "delivered"):
            return False
        wake.state = "retired"
        wake.reason = reason
        self.retire_calls.append((project_key, merge_sha, reason))
        return True


@dataclass
class DeliveryResult:
    delivered: bool
    reason: str = ""


@dataclass
class FakeDeliveryPort:
    """Records every delivery attempt; ``ready`` names the merge shas
    whose NEXT attempt succeeds -- a not-ready channel (merge sha absent
    from ``ready``) returns ``delivered=False`` without raising.
    ``bindings`` names the (thread_id, generation) a successful delivery
    for a project binds the wake to, so a reviewer-replacement scenario
    can assert exactly which binding each invoke landed on."""

    ready: set[str] = field(default_factory=set)
    calls: list[tuple[str, str]] = field(default_factory=list)
    bindings: dict[str, tuple[str, int]] = field(default_factory=dict)
    invoked_bindings: list[tuple[str, str, int]] = field(default_factory=list)

    async def deliver_ci_repair(self, project_key: str, wake: Any) -> DeliveryResult:
        self.calls.append((project_key, wake.merge_sha))
        if wake.merge_sha in self.ready:
            wake.state = "delivered"
            thread_id, generation = self.bindings.get(project_key, ("thr_default", 1))
            wake.thread_id = thread_id
            wake.generation = generation
            self.invoked_bindings.append((wake.merge_sha, thread_id, generation))
            return DeliveryResult(delivered=True, reason="delivered")
        return DeliveryResult(delivered=False, reason="channel not ready")


def _tick(
    acceptance: Acceptance, repairs: FakeCiRepairPort, delivery: FakeDeliveryPort
) -> CiSettlementTick:
    return CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=delivery,
        ci_policy=lambda _project_key: "circleci",
        now=lambda: NOW,
    )


def _wire(acceptance: Acceptance, *, issue_id: str = "ENG-9") -> None:
    """Wire terminal-outcome receipts, an originating assignment, and a
    Sol-owned worktree lease -- so a settlement can be observed as
    "lease fable + receipt + one ``review.ci_settled`` event", exactly
    as the coordinator's directed test coverage asks for."""

    _wire_terminal_outcomes(acceptance)  # pins ci_policy 'none'
    acceptance.service.ci_policy = lambda _project_key: "circleci"
    _assign(acceptance, issue_id=issue_id)
    leases = WorktreeLeases(acceptance.database, acceptance.events, now=lambda: NOW)
    acceptance.service.lease_transfer = leases
    _register_lease(acceptance, issue_id=issue_id)


def _settled_rows(acceptance: Acceptance) -> list[Any]:
    return acceptance.database.execute(
        "SELECT * FROM control_operations WHERE kind = 'review.settled' "
        "ORDER BY created_at ASC, rowid ASC"
    ).fetchall()


def _lease_row(acceptance: Acceptance, issue_id: str) -> Any:
    return acceptance.database.execute(
        "SELECT writer_role, submitted_candidate_sha FROM worktree_leases "
        "WHERE issue_id = ?",
        (issue_id,),
    ).fetchone()


@pytest.mark.asyncio
async def test_success_resolves_and_settles(acceptance: Acceptance) -> None:
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert _settled_rows(acceptance) == []

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )

    report = await tick.tick_project("demo")

    assert report == CiSettlementReport(
        project_key="demo",
        resolved=(outcome.merge_sha,),
        failed=(),
        settled_reviews=(outcome.review_id,),
        registered_repairs=(),
        delivered_repairs=(),
        reason=None,
    )
    lease_row = _lease_row(acceptance, "ENG-9")
    assert lease_row["writer_role"] == "builder"
    assert lease_row["submitted_candidate_sha"] is None
    [row] = _settled_rows(acceptance)
    assert row["dedup_key"] == f"review.settled:{outcome.review_id}"
    ci_settled = acceptance.database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = 'review.ci_settled' "
        "AND aggregate_id = ?",
        (outcome.review_id,),
    ).fetchone()
    assert ci_settled["n"] == 1
    assert repairs.wakes == {}
    assert delivery.calls == []

    # Idempotent: a second tick with no CI change writes nothing new.
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")
    report2 = await tick.tick_project("demo")
    assert report2.resolved == ()
    assert report2.settled_reviews == ()
    assert report2.reason == "no_outstanding_ci_items"
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert len(_settled_rows(acceptance)) == 1


@pytest.mark.asyncio
async def test_failure_registers_exactly_one_repair_wake_and_delivers_it_once(
    acceptance: Acceptance,
) -> None:
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=("job pytest failed",),
    )
    delivery.ready.add(outcome.merge_sha)

    report = await tick.tick_project("demo")

    assert report.project_key == "demo"
    assert report.resolved == ()
    assert report.failed == (outcome.merge_sha,)
    assert report.settled_reviews == ()
    assert report.registered_repairs == (outcome.merge_sha,)
    assert report.delivered_repairs == (outcome.merge_sha,)
    assert repairs.register_calls == [("demo", outcome.merge_sha)]
    assert delivery.calls == [("demo", outcome.merge_sha)]
    wake = repairs.ci_repair_wake("demo", outcome.merge_sha)
    assert wake is not None
    assert wake.state == "delivered"
    assert wake.pr_number == 14
    assert wake.candidate_sha == GOOD
    assert wake.packet.required_tests

    # A lease under CI custody stays sol, and no receipt is owed yet.
    lease_row = _lease_row(acceptance, "ENG-9")
    assert lease_row["writer_role"] == "sol"
    assert _settled_rows(acceptance) == []

    # Idempotent: a second tick registers nothing new (the tick checks
    # ``ci_repair_wake`` first and never re-registers an existing one)
    # and delivers nothing new (the wake is already 'delivered').
    report2 = await tick.tick_project("demo")
    assert report2.registered_repairs == ()
    assert report2.delivered_repairs == ()
    assert repairs.register_calls == [("demo", outcome.merge_sha)]
    assert delivery.calls == [("demo", outcome.merge_sha)]  # not attempted again


@pytest.mark.asyncio
async def test_lost_continuation_clear_is_discarded_then_next_boundary_fails_once(
    acceptance: Acceptance,
) -> None:
    """INFRA-333 correction 074bd1e4, required tests (1) and (2).

    (1) Worker X reads a prior continuation (tok-0/10); while X's
    CircleCI read is suspended, worker Y advances the durable
    continuation to tok-y/17; X then returns a CircleCI TERMINAL
    FAILURE from its now-stale view. X's clear correctly loses the
    compare-and-set -- this must discard X's CircleCI observation
    outright: no ledger transition, the winning (Y's) continuation
    unchanged, the item still unresolved.

    (2) At the next settlement boundary, driven through
    ``CiSettlementTick.tick_project``, the provider is resumed from
    exactly the winning token (tok-y); a terminal failure this time
    produces exactly one 'failed' ledger transition and one repair
    wake. A replay tick makes no further provider call and registers
    no second wake.
    """

    _wire(acceptance)
    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    merge_sha = outcome.merge_sha
    slug = f"gh/{REPOSITORY}"

    # Seed: circleci's history search exhausts once, storing continuation
    # tok-0/10 for this item. A second CiWindow bound to the SAME
    # database as ``acceptance`` -- the ledger and continuation are
    # durable state shared by every CiWindow instance over one database,
    # exactly like the two-connection races in test_ci_window.py.
    seed_port = ResumableStatusPort()
    seed_port.results[merge_sha] = CircleCiHistoryExhausted(
        slug, "main", merge_sha, 10, page_token="tok-0"
    )
    seed_window = CiWindow(
        database=acceptance.database,
        status=seed_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _project_key: "circleci",
    )
    seed_decision = seed_window.reconcile_at_intake("demo")
    assert seed_decision.kind == "clear"
    assert seed_window.lookup_continuation(
        "demo", merge_sha, "circleci", "main", merge_sha
    ) == ("tok-0", 10)

    # Worker Y races ahead (unguarded, exactly like ``reconcile_at_intake``
    # itself) and advances the continuation to tok-y/17.
    y_port = ResumableStatusPort()
    y_port.results[merge_sha] = CircleCiHistoryExhausted(
        slug, "main", merge_sha, 7, page_token="tok-y"
    )
    y_window = CiWindow(
        database=acceptance.database,
        status=y_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _project_key: "circleci",
    )

    def while_x_is_suspended() -> None:
        decision_y = y_window.reconcile_at_intake("demo")
        assert decision_y.kind == "clear"

    # Worker X's CircleCI search CONVERGES this time -- a terminal
    # failure, not another exhaustion -- from its stale tok-0 view,
    # attempting a CLEAR that must lose the CAS against Y's advance.
    x_port = InterleavingResumablePort(
        result=CiCheck(
            outcome="failure",
            reason="workflow build-test failed",
            evidence=("job pytest failed",),
        ),
        before_return=while_x_is_suspended,
    )
    x_window = CiWindow(
        database=acceptance.database,
        status=x_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _project_key: "circleci",
    )

    decision_x = x_window.reconcile_at_intake("demo")

    assert decision_x.kind == "clear"
    assert decision_x.unresolved == (merge_sha,)
    assert x_port.start_page_tokens == ["tok-0"]
    assert x_window.lookup_continuation(
        "demo", merge_sha, "circleci", "main", merge_sha
    ) == ("tok-y", 17)
    ledger_row = acceptance.database.execute(
        "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (merge_sha,),
    ).fetchone()
    assert ledger_row["state"] == "unresolved"

    # --- required test (2): the next settlement boundary -------------
    settle_port = ResumableStatusPort()
    settle_port.results[merge_sha] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=("job pytest failed",),
    )
    settle_window = CiWindow(
        database=acceptance.database,
        status=settle_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _project_key: "circleci",
    )
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    delivery.ready.add(merge_sha)
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=settle_window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=delivery,
        ci_policy=lambda _project_key: "circleci",
        now=lambda: NOW,
    )

    report = await tick.tick_project("demo")

    assert settle_port.start_page_tokens == ["tok-y"]
    assert report.failed == (merge_sha,)
    assert report.registered_repairs == (merge_sha,)
    assert report.delivered_repairs == (merge_sha,)
    wake = repairs.ci_repair_wake("demo", merge_sha)
    assert wake is not None
    assert wake.state == "delivered"
    failed_rows = acceptance.database.execute(
        "SELECT COUNT(*) AS n FROM ci_merge_ledger WHERE project_key = 'demo' "
        "AND merge_sha = ? AND state = 'failed'",
        (merge_sha,),
    ).fetchone()
    assert failed_rows["n"] == 1
    assert (
        settle_window.lookup_continuation(
            "demo", merge_sha, "circleci", "main", merge_sha
        )
        is None
    )

    # Replay: no further provider call, no second wake.
    replay = await tick.tick_project("demo")
    assert settle_port.calls == [(slug, "main", merge_sha)]
    assert replay.registered_repairs == ()
    assert replay.delivered_repairs == ()
    assert repairs.register_calls == [("demo", merge_sha)]
    assert delivery.calls == [("demo", merge_sha)]


@pytest.mark.asyncio
async def test_not_ready_delivery_stays_pending_and_a_later_tick_delivers_once(
    acceptance: Acceptance,
) -> None:
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()  # nothing marked ready yet
    tick = _tick(acceptance, repairs, delivery)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )

    first = await tick.tick_project("demo")
    assert first.registered_repairs == (outcome.merge_sha,)
    assert first.delivered_repairs == ()
    wake = repairs.ci_repair_wake("demo", outcome.merge_sha)
    assert wake is not None
    assert wake.state == "pending"
    assert delivery.calls == [("demo", outcome.merge_sha)]

    # A second tick with the channel still not ready retries delivery
    # but still does not deliver -- never re-registers (the tick checks
    # ``ci_repair_wake`` first and never re-registers an existing one).
    second = await tick.tick_project("demo")
    assert second.registered_repairs == ()
    assert second.delivered_repairs == ()
    assert repairs.register_calls == [("demo", outcome.merge_sha)]
    assert delivery.calls == [
        ("demo", outcome.merge_sha),
        ("demo", outcome.merge_sha),
    ]
    assert wake.state == "pending"

    # The channel becomes ready: the very next tick delivers exactly
    # once.
    delivery.ready.add(outcome.merge_sha)
    third = await tick.tick_project("demo")
    assert third.delivered_repairs == (outcome.merge_sha,)
    assert wake.state == "delivered"
    assert delivery.calls[-1] == ("demo", outcome.merge_sha)

    # A fourth tick makes no further delivery attempt.
    fourth = await tick.tick_project("demo")
    assert fourth.delivered_repairs == ()
    assert len(delivery.calls) == 3


@pytest.mark.asyncio
async def test_policy_none_with_nothing_outstanding_is_a_no_op(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)  # policy 'none'
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=delivery,
        ci_policy=lambda _project_key: "none",
        now=lambda: NOW,
    )

    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    report = await tick.tick_project("demo")

    assert report == CiSettlementReport(project_key="demo", reason="policy_none")
    assert repairs.register_calls == []
    assert delivery.calls == []
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_policy_none_resolves_an_outstanding_merge_on_the_ordinary_tick(
    acceptance: Acceptance,
) -> None:
    """INFRA-340 (same-SHA retry regression, live INFRA-346 evidence):
    before this fix, ``tick_project`` short-circuited entirely for any
    non-'circleci' policy, so a declared no-CI project's unresolved
    merged item advanced only when the NEXT candidate for that exact
    project was emitted (``CircleCiIntakeGate.validate`` ->
    ``CiWindow.reconcile_event``) -- which never comes while the window
    itself stays full, stranding an accepted successor behind healthy,
    already-resolvable no-CI merges. The ordinary periodic tick must
    resolve it itself, with zero CircleCI calls, exactly as
    ``CiWindow.reconcile_at_intake`` already can.

    The window here is wired to the SAME 'none' policy as the tick --
    exactly how ``merge_flow.build_merge_flow`` wires both from the one
    ``settings.projects[project_key].ci`` source in production -- unlike
    ``acceptance.window`` (built with the harness's 'circleci' default)
    which ``_wire_terminal_outcomes`` alone does not repoint.
    """

    _wire_terminal_outcomes(acceptance)  # policy 'none' (review settlement)
    none_window = CiWindow(
        database=acceptance.database,
        status=acceptance.ci,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _project_key: "none",
    )
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=none_window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=delivery,
        ci_policy=lambda _project_key: "none",
        now=lambda: NOW,
    )

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    assert [item.merge_sha for item in none_window.unresolved_items("demo")] == [
        outcome.merge_sha
    ]

    report = await tick.tick_project("demo")

    assert report.project_key == "demo"
    assert report.resolved == (outcome.merge_sha,)
    assert report.reason is None
    assert none_window.unresolved_items("demo") == ()
    assert acceptance.ci.calls == []  # resolved with zero CircleCI calls
    assert repairs.register_calls == []
    assert delivery.calls == []

    # Idempotent: a second tick has nothing left outstanding, so it
    # takes the ordinary no-outstanding-items short-circuit again.
    second = await tick.tick_project("demo")
    assert second.resolved == ()
    assert second.reason == "policy_none"


@pytest.mark.asyncio
async def test_unrelated_branch_and_window_behaviour_is_unchanged_by_the_tick(
    acceptance: Acceptance,
) -> None:
    """A2 must not alter the existing window semantics -- a failed
    candidate's branch never blocks an unrelated issue branch (INFRA-165
    acceptance criterion 5, still enforced by ``CircleCiIntakeGate``,
    exercised end-to-end here through the tick's own
    ``reconcile_at_intake`` call)."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    failing = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[failing.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    await tick.tick_project("demo")
    assert acceptance.window.stored_failure("demo") is not None

    # An unrelated issue on a DIFFERENT branch still merges and reaches
    # Done while the failure is outstanding.
    other = await acceptance.submit("ENG-10", sha="7" * 40, pr_number=21)
    assert other.state == "merged"
    assert acceptance.queue.get("ENG-10").state.value == "done"


@pytest.mark.asyncio
async def test_tick_aggregates_every_configured_project(
    acceptance: Acceptance,
) -> None:
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )

    reports = await tick.tick()

    assert [report.project_key for report in reports] == list(PROJECTS)
    [report] = reports
    assert report.settled_reviews == (outcome.review_id,)


# -- durable wake state machine (INFRA-249 correction, Reviewer packet 1) --


@pytest.mark.asyncio
async def test_reviewer_replacement_reopens_the_delivered_wake_and_redelivers_once(
    acceptance: Acceptance,
) -> None:
    # Reviewer packet 1(b): a wake delivered to a thread that is later
    # replaced (begin_replacement/complete_replacement to a new thread
    # and generation) must not sit ``duplicate_delivered`` on the
    # retired binding forever -- the tick transfers it to the CURRENT
    # ready binding and delivers it there exactly once.
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    repairs.live_binding["demo"] = ("thr_old", 1)
    delivery.bindings["demo"] = ("thr_old", 1)
    delivery.ready.add(outcome.merge_sha)

    first = await tick.tick_project("demo")
    assert first.delivered_repairs == (outcome.merge_sha,)
    assert first.reopened_repairs == ()
    wake = repairs.ci_repair_wake("demo", outcome.merge_sha)
    assert (wake.state, wake.thread_id, wake.generation) == (
        "delivered",
        "thr_old",
        1,
    )
    assert delivery.calls == [("demo", outcome.merge_sha)]

    # Sol is replaced: a new (thread_id, generation) binding goes ready.
    repairs.live_binding["demo"] = ("thr_new", 2)
    delivery.bindings["demo"] = ("thr_new", 2)

    second = await tick.tick_project("demo")

    assert second.reopened_repairs == (outcome.merge_sha,)
    assert repairs.reopen_calls == [("demo", outcome.merge_sha)]
    assert second.delivered_repairs == (outcome.merge_sha,)
    wake_after = repairs.ci_repair_wake("demo", outcome.merge_sha)
    assert (wake_after.state, wake_after.thread_id, wake_after.generation) == (
        "delivered",
        "thr_new",
        2,
    )
    assert delivery.calls == [
        ("demo", outcome.merge_sha),
        ("demo", outcome.merge_sha),
    ]
    # One invoke on the old thread, one on the new -- the retired binding
    # is never re-invoked.
    assert delivery.invoked_bindings == [
        (outcome.merge_sha, "thr_old", 1),
        (outcome.merge_sha, "thr_new", 2),
    ]

    # The binding is unchanged: a third tick writes nothing further.
    third = await tick.tick_project("demo")
    assert third.reopened_repairs == ()
    assert third.delivered_repairs == ()
    assert repairs.reopen_calls == [("demo", outcome.merge_sha)]
    assert delivery.calls == [
        ("demo", outcome.merge_sha),
        ("demo", outcome.merge_sha),
    ]


@pytest.mark.asyncio
async def test_a_resolved_failure_retires_its_delivered_wake_while_a_sibling_still_delivers(  # noqa: E501
    acceptance: Acceptance,
) -> None:
    # Reviewer packet 1(c): failure A registers (and here, is delivered)
    # while a successor resolves it outside this tick's own delivery
    # path (a reviewer repair, a rework close, or -- as modelled here --
    # a direct ledger correction); the tick must retire A rather than
    # dispatch it again, while an ordinary still-failing sibling B in the
    # SAME project is unaffected and still delivers.
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    a = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[a.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    delivery.ready.add(a.merge_sha)

    first = await tick.tick_project("demo")
    assert first.registered_repairs == (a.merge_sha,)
    assert first.delivered_repairs == (a.merge_sha,)
    assert repairs.ci_repair_wake("demo", a.merge_sha).state == "delivered"

    # A's failure stops being actionable through a path this tick did not
    # itself drive -- the window now has nothing outstanding for A.
    acceptance.window.mark_corrected("demo", a.merge_sha)

    b = await acceptance.submit("ENG-10", sha="7" * 40, pr_number=21)
    acceptance.ci.results[b.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    delivery.ready.add(b.merge_sha)

    second = await tick.tick_project("demo")

    assert second.retired_repairs == (a.merge_sha,)
    assert second.registered_repairs == (b.merge_sha,)
    assert second.delivered_repairs == (b.merge_sha,)
    assert repairs.ci_repair_wake("demo", a.merge_sha).state == "retired"
    assert repairs.ci_repair_wake("demo", b.merge_sha).state == "delivered"
    assert repairs.retire_calls == [("demo", a.merge_sha, repairs.retire_calls[0][2])]
    # A is never dispatched again this tick -- only B is invoked (the
    # first tick's own delivery of A is still the earlier, cumulative
    # entry).
    assert delivery.calls == [("demo", a.merge_sha), ("demo", b.merge_sha)]

    retire_calls_after = list(repairs.retire_calls)
    delivery_calls_after = list(delivery.calls)
    third = await tick.tick_project("demo")
    assert third.retired_repairs == ()
    assert third.registered_repairs == ()
    assert third.delivered_repairs == ()
    assert repairs.retire_calls == retire_calls_after
    assert delivery.calls == delivery_calls_after


@pytest.mark.asyncio
async def test_a_pending_wake_is_retired_even_when_the_window_has_nothing_outstanding(
    acceptance: Acceptance,
) -> None:
    # Reviewer packet 1(c), the exact reported recurrence: "the next tick
    # still dispatches pending A despite current failed_items being
    # empty." Once the window has nothing outstanding at all for the
    # project, the tick takes the early ``no_outstanding_ci_items`` path
    # -- retirement must not be skipped past that early return, or a
    # never-delivered wake for an already-resolved failure would sit
    # pending forever and dispatch on some later tick.
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()  # nothing ever marked ready
    tick = _tick(acceptance, repairs, delivery)

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    first = await tick.tick_project("demo")
    assert first.registered_repairs == (outcome.merge_sha,)
    assert repairs.ci_repair_wake("demo", outcome.merge_sha).state == "pending"
    # The first tick DID attempt (and fail) delivery once, since the
    # channel was never marked ready -- that attempt is the baseline
    # every later assertion below is relative to.
    delivery_calls_after_first = list(delivery.calls)
    assert delivery_calls_after_first == [("demo", outcome.merge_sha)]

    acceptance.window.mark_corrected("demo", outcome.merge_sha)
    assert acceptance.window.failed_items("demo") == ()
    assert acceptance.window.unresolved_items("demo") == ()

    second = await tick.tick_project("demo")

    assert second.reason == "no_outstanding_ci_items"
    assert second.retired_repairs == (outcome.merge_sha,)
    assert repairs.ci_repair_wake("demo", outcome.merge_sha).state == "retired"
    # No NEW dispatch attempt once retired -- the early-return path never
    # calls delivery again either.
    assert delivery.calls == delivery_calls_after_first

    retire_calls_after = list(repairs.retire_calls)
    third = await tick.tick_project("demo")
    assert third.retired_repairs == ()
    assert repairs.retire_calls == retire_calls_after


# --- INFRA-288 (Sol correction 23a25779 packet 4) --------------------------


@pytest.mark.asyncio
async def test_the_tick_drives_the_stacked_candidate_reconciliation(
    acceptance: Acceptance,
) -> None:
    """The idempotent stacked-candidate convergence pass rides the real
    periodic production cadence, not just the resume boundary: every
    ``CiSettlementTick`` pass drives it, once per project."""

    calls: list[str | None] = []
    original = acceptance.service.reconcile_stacked_candidates

    async def _spy(project_key: str | None = None) -> tuple[Any, ...]:
        calls.append(project_key)
        return await original(project_key)

    acceptance.service.reconcile_stacked_candidates = _spy  # type: ignore[method-assign]
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    report = await _tick(acceptance, repairs, delivery).tick_project("demo")
    assert calls == ["demo"]
    assert isinstance(report, CiSettlementReport)

    # Every configured project is driven by the whole-fleet tick too.
    calls.clear()
    await _tick(acceptance, repairs, delivery).tick()
    assert calls == list(PROJECTS)


@pytest.mark.asyncio
async def test_a_failing_reconciliation_never_stops_the_ci_tick(
    acceptance: Acceptance,
) -> None:
    """Fail-soft: the reconciliation is convergence work, never a reason
    to abandon the CI settlement pass this tick exists for."""

    async def _boom(project_key: str | None = None) -> tuple[Any, ...]:
        raise RuntimeError("reconciliation unavailable")

    acceptance.service.reconcile_stacked_candidates = _boom  # type: ignore[method-assign]
    report = await _tick(
        acceptance, FakeCiRepairPort(), FakeDeliveryPort()
    ).tick_project("demo")
    assert isinstance(report, CiSettlementReport)


# --- INFRA-333: CiSettlementTick over TWO required CI authorities ----------

MULTI_MERGE_A = "a1" * 20
MULTI_MERGE_B = "b2" * 20
_MULTI_AUTHORITIES = ("circleci", "github_actions")


def _multi_authority_tick(
    acceptance: Acceptance,
    github_port: ScriptedStatusPort,
    repairs: FakeCiRepairPort,
    delivery: FakeDeliveryPort,
) -> CiSettlementTick:
    """Wire ``acceptance``'s real, Database-backed window and
    ``ReviewService`` for BOTH CircleCI and GitHub Actions authorities.

    ``Acceptance`` (``tests/integration/test_codex_merge_acceptance.py``)
    composes its ``CiWindow`` with only a CircleCI-shaped port and no
    ``ci_policy`` override, since every other suite exercising it is
    single-authority. INFRA-333 needs a second, scripted GitHub Actions
    port and a tuple ``ci_policy`` wired into that SAME window and
    service, so the two authorities are evaluated against the one real
    ledger every other assertion in this file already trusts.
    """

    acceptance.window._github_status = github_port
    acceptance.window._ci_policy = lambda _project_key: _MULTI_AUTHORITIES
    acceptance.service.ci_policy = lambda _project_key: _MULTI_AUTHORITIES
    return CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=delivery,
        ci_policy=lambda _project_key: _MULTI_AUTHORITIES,
        now=lambda: NOW,
    )


@pytest.mark.asyncio
async def test_multi_authority_github_failure_registers_one_repair(
    acceptance: Acceptance,
) -> None:
    """Two unresolved merges under BOTH required authorities: MERGE_A's
    CircleCI succeeds but its GitHub Actions run fails -- exactly ONE
    failed row and ONE registered repair wake for MERGE_A, and MERGE_B
    (nonterminal on both ports, never scripted) stays untouched."""

    github_port = ScriptedStatusPort()
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _multi_authority_tick(acceptance, github_port, repairs, delivery)

    acceptance.window.record_merge(_proven_merge(MULTI_MERGE_A, pr_number=14))
    acceptance.window.record_merge(
        _proven_merge(
            MULTI_MERGE_B,
            pr_number=15,
            candidate_sha="9" * 40,
            candidate_branch="feature/eng-10",
        )
    )
    acceptance.ci.results[MULTI_MERGE_A] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    github_port.results[MULTI_MERGE_A] = CiCheck(
        outcome="failure",
        reason="check Lint failure",
        evidence=("check Lint run 99 https://example/actions/runs/99 failure",),
    )

    report = await tick.tick_project("demo")

    assert report.failed == (MULTI_MERGE_A,)
    assert report.registered_repairs == (MULTI_MERGE_A,)
    assert report.resolved == ()
    unresolved = acceptance.window.unresolved_items("demo")
    assert [item.merge_sha for item in unresolved] == [MULTI_MERGE_B]
    assert len(repairs.wakes) == 1
    assert repairs.wakes[("demo", MULTI_MERGE_A)] is not None

    ledger_rows = acceptance.database.execute(
        "SELECT merge_sha FROM ci_merge_ledger "
        "WHERE project_key = 'demo' AND state = 'failed'"
    ).fetchall()
    assert [row["merge_sha"] for row in ledger_rows] == [MULTI_MERGE_A]


@pytest.mark.asyncio
async def test_multi_authority_github_read_error_reports_it_and_registers_nothing(
    acceptance: Acceptance,
) -> None:
    """A GitHub Actions read error is journaled as an observation failure
    -- surfaced on the report -- and the item stays unresolved, never
    treated as a failure that would register a repair wake."""

    github_port = ScriptedStatusPort()
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _multi_authority_tick(acceptance, github_port, repairs, delivery)

    acceptance.window.record_merge(_proven_merge(MULTI_MERGE_A))
    acceptance.ci.results[MULTI_MERGE_A] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    github_port.results[MULTI_MERGE_A] = GitHubError(
        "GitHub check-runs read returned status 500"
    )

    report = await tick.tick_project("demo")

    assert report.registered_repairs == ()
    assert report.failed == ()
    assert report.resolved == ()
    assert report.observation_errors == (
        (
            MULTI_MERGE_A,
            "github_actions",
            "GitHub check-runs read returned status 500",
        ),
    )
    assert repairs.wakes == {}
    assert acceptance.window.unresolved_items("demo")[0].merge_sha == MULTI_MERGE_A
    assert "reconciliation unavailable" not in (report.reason or "")


# --- INFRA-364 (custody-bound repair for a real, nonterminal-classified
# CI failure with no repair wake) --------------------------------------

OTHER_SHA = "00d333".ljust(40, "c")
CUSTODY_SHA = "00d444".ljust(40, "d")
CUSTODY_BRANCH = "feature/1all-3283"


def _wire_second_issue(acceptance: Acceptance, *, issue_id: str) -> None:
    """Assign and lease a second issue under the same ``_wire`` cadence
    -- ``_wire`` itself only sets up ENG-9's own assignment/lease and
    the shared CI-custody/terminal-outcome wiring, which is per-project,
    not per-issue."""

    _assign(acceptance, issue_id=issue_id)
    _register_lease(
        acceptance, issue_id=issue_id, submitted_candidate_sha=OTHER_SHA
    )


async def _seed_unresolved_origin_via_successor(
    acceptance: Acceptance, tick: CiSettlementTick
) -> tuple[Any, Any]:
    """The exact PR2/INFRA-364 shape, built entirely through the real
    ``submit``/``CiSettlementTick`` production cadence: issue A's merge
    fails CI and gets an ordinary repair wake; issue B's merge lands
    next on the same integration branch while nonterminal
    (``outcome="nonterminal"`` -- the CircleCI adapter classification
    that never itself becomes 'failed'); the next tick supersedes A
    with B (``successful_successor``) and retires A's now-moot wake.
    B stays durably ``unresolved`` -- no repair wake is ever registered
    for it, since a wake only ever registers on a 'failed' transition.
    Returns ``(outcome_a, outcome_b)``."""

    outcome_a = await acceptance.submit("ENG-9", sha=GOOD, pr_number=14)
    acceptance.ci.results[outcome_a.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    first = await tick.tick_project("demo")
    assert first.failed == (outcome_a.merge_sha,)

    _wire_second_issue(acceptance, issue_id="ENG-10")
    outcome_b = await acceptance.submit("ENG-10", sha=OTHER_SHA, pr_number=15)
    acceptance.ci.results[outcome_b.merge_sha] = CiCheck(
        outcome="nonterminal", reason="workflow build-test running"
    )
    second = await tick.tick_project("demo")
    assert second.resolved == ()
    assert second.retired_repairs == (outcome_a.merge_sha,)

    assert (
        acceptance.window.resolve_lineage("demo", outcome_a.merge_sha).terminal
        == outcome_b.merge_sha
    )
    assert (
        acceptance.window.resolve_lineage("demo", outcome_a.merge_sha).terminal_state
        == "unresolved"
    )
    return outcome_a, outcome_b


def _custody_corrective(unresolved_merge_sha: str) -> ProvenMerge:
    return ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=3615,
        candidate_sha=CUSTODY_SHA,
        candidate_branch=CUSTODY_BRANCH,
        merge_sha="c1" + unresolved_merge_sha[2:],
        integration_branch="main",
        relation="reviewed_tree_equivalent",
    )


def _bind_custody(acceptance: Acceptance, *, unresolved_merge_sha: str) -> ProvenMerge:
    corrective = _custody_corrective(unresolved_merge_sha)
    with acceptance.database.transaction() as connection:
        acceptance.window.bind_custody_repair_in(
            connection,
            "demo",
            unresolved_merge_sha=unresolved_merge_sha,
            corrective=corrective,
            custody_pr_number=corrective.pr_number,
            custody_head_sha=corrective.candidate_sha,
            custody_repository=corrective.repository,
            custody_branch=corrective.candidate_branch,
        )
    return corrective


@pytest.mark.asyncio
async def test_custody_bound_corrective_settles_the_whole_lineage_green_with_no_wake(
    acceptance: Acceptance,
) -> None:
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    outcome_a, outcome_b = await _seed_unresolved_origin_via_successor(
        acceptance, tick
    )
    corrective = _bind_custody(acceptance, unresolved_merge_sha=outcome_b.merge_sha)

    # No repair wake was ever registered for B, and binding custody
    # registers none either -- this is the whole point of the custody
    # protocol for a real failure the adapter never classifies terminal.
    assert repairs.ci_repair_wake("demo", outcome_b.merge_sha) is None
    assert repairs.ci_repair_wake("demo", corrective.merge_sha) is None

    acceptance.ci.results[corrective.merge_sha] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    report = await tick.tick_project("demo")

    assert report.resolved == (corrective.merge_sha,)
    assert set(report.settled_reviews) == {
        outcome_a.review_id,
        outcome_b.review_id,
    }
    assert report.registered_repairs == ()
    assert report.delivered_repairs == ()
    assert repairs.register_calls == [("demo", outcome_a.merge_sha)]  # from A only
    # A's own wake got exactly one delivery attempt back when it first
    # registered (A's channel was never marked ready); the custody
    # bind and the corrective's own green settlement register or
    # attempt delivery of no wake at all.
    assert delivery.calls == [("demo", outcome_a.merge_sha)]

    assert acceptance.window.resolve_lineage("demo", outcome_a.merge_sha) == (
        LineageResolution(
            origin=outcome_a.merge_sha,
            terminal=corrective.merge_sha,
            terminal_state="resolved",
            chain=(outcome_a.merge_sha, outcome_b.merge_sha, corrective.merge_sha),
            kind_chain=("successful_successor", "reviewer_ci_repair"),
        )
    )

    for outcome in (outcome_a, outcome_b):
        rows = _settled_rows(acceptance)
        dedup_keys = {row["dedup_key"] for row in rows}
        assert f"review.settled:{outcome.review_id}" in dedup_keys
        lease_row = _lease_row(acceptance, outcome.issue_id)
        assert lease_row["writer_role"] == "builder"
        ci_settled = acceptance.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'review.ci_settled' AND aggregate_id = ?",
            (outcome.review_id,),
        ).fetchone()
        assert ci_settled is not None
        payload = json.loads(ci_settled["payload_json"])
        assert payload["resolved_merge_sha"] == corrective.merge_sha


@pytest.mark.asyncio
async def test_custody_bound_corrective_failing_ci_stays_unresolved_no_origin_touch(
    acceptance: Acceptance,
) -> None:
    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)

    outcome_a, outcome_b = await _seed_unresolved_origin_via_successor(
        acceptance, tick
    )
    corrective = _bind_custody(acceptance, unresolved_merge_sha=outcome_b.merge_sha)

    origin_rows_before = acceptance.database.execute(
        "SELECT merge_sha, state, correction_json FROM ci_merge_ledger "
        "WHERE merge_sha IN (?, ?) ORDER BY merge_sha",
        (outcome_a.merge_sha, outcome_b.merge_sha),
    ).fetchall()
    origin_snapshot_before = [dict(row) for row in origin_rows_before]

    acceptance.ci.results[corrective.merge_sha] = CiCheck(
        outcome="failure", reason="the same CircleCI job still fails"
    )
    report = await tick.tick_project("demo")

    assert report.resolved == ()
    assert report.failed == (corrective.merge_sha,)
    assert report.settled_reviews == ()
    row = acceptance.database.execute(
        "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?",
        (corrective.merge_sha,),
    ).fetchone()
    assert row["state"] == "failed"

    # The origin (A and B) is completely untouched by the corrective's
    # own failure -- no state change, no correction_json rewrite.
    origin_rows_after = acceptance.database.execute(
        "SELECT merge_sha, state, correction_json FROM ci_merge_ledger "
        "WHERE merge_sha IN (?, ?) ORDER BY merge_sha",
        (outcome_a.merge_sha, outcome_b.merge_sha),
    ).fetchall()
    assert [dict(row) for row in origin_rows_after] == origin_snapshot_before

    assert acceptance.window.resolve_lineage("demo", outcome_a.merge_sha) == (
        LineageResolution(
            origin=outcome_a.merge_sha,
            terminal=corrective.merge_sha,
            terminal_state="failed",
            chain=(outcome_a.merge_sha, outcome_b.merge_sha, corrective.merge_sha),
            kind_chain=("successful_successor", "reviewer_ci_repair"),
        )
    )

    for outcome in (outcome_a, outcome_b):
        lease_row = _lease_row(acceptance, outcome.issue_id)
        assert lease_row["writer_role"] == "sol"
        assert not any(
            row["dedup_key"] == f"review.settled:{outcome.review_id}"
            for row in _settled_rows(acceptance)
        )

    # The corrective's own fresh failure DOES register/attempt its own
    # ordinary repair wake -- that is the next, separate repair cycle
    # (bind_reviewer_repair_in over IT), not this test's concern.
    assert repairs.ci_repair_wake("demo", corrective.merge_sha) is not None


@pytest.mark.asyncio
async def test_ci_settlement_reaches_inner_delivery_through_real_contract_wrapper(
    acceptance: Acceptance,
) -> None:
    """Live integration defect: in production ``merge_flow.
    build_merge_flow`` wires ``CiSettlementTick`` to ``ContractAwareDelivery``
    (``contract_delivery = ContractAwareDelivery(merger=merger,
    inner=delivery)``), never directly to ``CodexQueueDelivery`` -- the
    SAME wrapped adapter ``turns`` (``MergerTurnService``) is composed
    with. Before the fix, ``ContractAwareDelivery`` had no
    ``deliver_ci_repair`` at all, so ``ci-settle``'s
    ``await self._delivery.deliver_ci_repair(project_key, wake)`` raised
    ``AttributeError`` the moment a real CI failure needed a repair
    delivered.

    This drives that exact composition -- the REAL ``ContractAwareDelivery``
    wrapping a fake inner delivery -- through ``CiSettlementTick``'s
    CI-repair branch, and asserts the call reaches the inner delivery
    with the exact ``project_key`` and wake, returning its result
    unchanged.

    The wrapping channel (``stored_channel`` in ``Acceptance.__init__``)
    is left at its default, pre-contract state (``contract_version`` is
    NULL) -- the exact state ``deliver`` treats as "adopt the contract on
    the next real intake". CI-repair delivery carries no ``WakeEvent``
    and ``codex_queue._render_ci_repair`` never reads the review
    contract, so the candidate-intake contract gate ``deliver``
    implements must not apply here: the wake reaches the inner delivery
    unprefixed, and nothing is recorded as adopted.
    """
    from hermes_orchestrator.codex_merger import (
        MERGER_CONTRACT_ADOPTED_EVENT,
        ContractAwareDelivery,
    )

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    inner_delivery = FakeDeliveryPort()
    contract_delivery = ContractAwareDelivery(
        merger=acceptance.merger, inner=inner_delivery
    )
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=contract_delivery,
        ci_policy=lambda _project_key: "circleci",
        now=lambda: NOW,
    )

    contract_version_before = acceptance.database.scalar(
        "SELECT contract_version FROM reviewer_channels WHERE project_key = 'demo'"
    )
    assert contract_version_before is None  # stale/pre-contract, as documented above

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=("job pytest failed",),
    )
    inner_delivery.ready.add(outcome.merge_sha)

    report = await tick.tick_project("demo")

    assert report.registered_repairs == (outcome.merge_sha,)
    assert report.delivered_repairs == (outcome.merge_sha,)
    # Reached the REAL inner delivery, through the REAL wrapper, with
    # the exact project_key and wake -- no AttributeError, no
    # substitution.
    assert inner_delivery.calls == [("demo", outcome.merge_sha)]
    wake = repairs.ci_repair_wake("demo", outcome.merge_sha)
    assert wake is not None
    assert wake.state == "delivered"

    # The candidate-intake contract gate never fired for this CI-repair
    # delivery: the channel's contract_version is untouched and nothing
    # was journaled as adopted.
    assert (
        acceptance.database.scalar(
            "SELECT contract_version FROM reviewer_channels "
            "WHERE project_key = 'demo'"
        )
        is None
    )
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?",
            (MERGER_CONTRACT_ADOPTED_EVENT,),
        )
        == 0
    )


# --- INFRA-375 (Sol correction 558fe7f6, PACKET 5): a stale failed-item
# snapshot must never reach registration or external delivery
# ------------------------------------------------------------------------
#
# ``CiSettlementTick.tick_project`` reads ``failed_items`` ONCE, then
# retires against that snapshot before registering and delivering every
# item it names. Every test above uses ``FakeCiRepairPort``, which never
# consults the ledger at all, so it cannot reproduce the exact defect Sol
# found: the tests below wire the tick to the REAL ``CodexMerger`` --
# ``acceptance.merger`` -- as the repair port, so ``register_ci_repair``'s
# own competing-mutation-safe re-read of ``ci_merge_ledger`` is actually
# exercised.


def _install_seam_before_retire_and_registration(
    tick: CiSettlementTick, effect: Any
) -> Any:
    """Monkeypatch ``tick._retire_non_actionable_repairs`` so ``effect()``
    runs exactly once, immediately BEFORE that call -- the exact gap
    Sol's correction names: ``failed_shas`` (the caller's own
    ``failed_items`` snapshot) is already captured and fixed by the time
    this fires, so retirement still runs against the STALE snapshot
    (proving it correctly does nothing for the merge sha ``effect``
    corrects), and the registration loop right after it iterates the
    exact same stale ``failed_items`` local -- the real race window this
    seam reproduces regardless of how many times ``window.failed_items``
    itself is called in this particular pass. Returns the original bound
    method so the caller can restore it afterwards."""

    original = tick._retire_non_actionable_repairs
    fired = False

    def _seam(project_key: str, failed_shas: frozenset[str]) -> tuple[str, ...]:
        nonlocal fired
        if not fired:
            fired = True
            effect()
        return original(project_key, failed_shas)

    tick._retire_non_actionable_repairs = _seam  # type: ignore[method-assign]
    return original


@pytest.mark.asyncio
async def test_registration_refuses_a_failed_item_a_concurrent_successful_successor_already_corrected(  # noqa: E501
    acceptance: Acceptance,
) -> None:
    """Required test (1): two REAL, independent database connections and
    a seam firing between the tick's ``failed_items`` snapshot and its
    own registration write. The second connection commits the real
    successful-successor ledger transition
    (``CiWindow._supersede_failure_with_newer_head``, reached through the
    public ``record_merge`` + ``reconcile_at_intake``) for the EXACT same
    merge sha the first tick's snapshot still names 'failed'. The tick
    must register nothing, deliver nothing, and write nothing: replay is
    a zero-write no-op."""

    _wire(acceptance)
    delivery = FakeDeliveryPort()
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=acceptance.merger,
        delivery=delivery,
        ci_policy=lambda _project_key: "circleci",
        now=lambda: NOW,
    )

    a = await acceptance.submit("ENG-9", sha=GOOD)
    assert a.state == "merged"
    acceptance.ci.results[a.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    delivery.ready.add(a.merge_sha)

    rows_before = [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]
    events_before = int(acceptance.database.scalar("SELECT count(*) FROM events"))

    second_db = Database.open(acceptance.root / "state.db")
    try:
        second_window = CiWindow(
            database=second_db,
            status=acceptance.ci,
            max_unresolved=2,
            now=lambda: NOW,
        )

        def _commit_successful_successor() -> None:
            second_window.record_merge(
                ProvenMerge(
                    project_key="demo",
                    repository=REPOSITORY,
                    pr_number=99,
                    candidate_sha="9" * 40,
                    candidate_branch="feature/eng-99",
                    merge_sha="5" * 40,
                    integration_branch="main",
                    relation="reviewed_tree_equivalent",
                )
            )
            decision = second_window.reconcile_at_intake("demo")
            assert decision.kind in ("clear", "deferred_window_full")

        original = _install_seam_before_retire_and_registration(
            tick, _commit_successful_successor
        )
        try:
            report = await tick.tick_project("demo")
        finally:
            tick._retire_non_actionable_repairs = original  # type: ignore[method-assign]
    finally:
        second_db.close()

    # Non-actionable: nothing registered, nothing delivered.
    assert report.registered_repairs == ()
    assert report.delivered_repairs == ()
    assert acceptance.merger.ci_repair_wake("demo", a.merge_sha) is None
    assert delivery.calls == []

    # Zero-write refusal: byte-identical rows and an unchanged event total.
    rows_after = [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]
    assert rows_after == rows_before
    assert int(acceptance.database.scalar("SELECT count(*) FROM events")) == (
        events_before
    )

    # The successor's own correction is exactly what committed durably.
    assert (
        acceptance.database.scalar(
            "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
            "AND merge_sha = ?",
            (a.merge_sha,),
        )
        == "corrected"
    )

    # A later ordinary tick converges cleanly: nothing was ever
    # registered, so there is nothing left to retire or deliver either.
    report2 = await tick.tick_project("demo")
    assert report2.registered_repairs == ()
    assert report2.retired_repairs == ()
    assert report2.delivered_repairs == ()
    assert delivery.calls == []


@pytest.mark.asyncio
async def test_registration_refuses_a_failed_item_a_concurrent_reviewer_repair_already_corrected(  # noqa: E501
    acceptance: Acceptance,
) -> None:
    """Required test (1)/(2): repeats the exact same race, but the
    competing correction is a reviewer repair
    (``CiWindow.bind_reviewer_repair``) rather than a successful
    successor -- the other real transition Sol's correction names."""

    _wire(acceptance)
    delivery = FakeDeliveryPort()
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=acceptance.merger,
        delivery=delivery,
        ci_policy=lambda _project_key: "circleci",
        now=lambda: NOW,
    )

    a = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[a.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    delivery.ready.add(a.merge_sha)

    rows_before = [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]
    events_before = int(acceptance.database.scalar("SELECT count(*) FROM events"))

    second_db = Database.open(acceptance.root / "state.db")
    try:
        second_window = CiWindow(
            database=second_db,
            status=acceptance.ci,
            max_unresolved=2,
            now=lambda: NOW,
        )
        corrective = ProvenMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=99,
            candidate_sha="9" * 40,
            candidate_branch="feature/eng-9-repair",
            merge_sha="5" * 40,
            integration_branch="main",
            relation="reviewed_tree_equivalent",
        )

        def _commit_reviewer_repair() -> None:
            second_window.bind_reviewer_repair(
                "demo", failed_merge_sha=a.merge_sha, corrective=corrective
            )

        original = _install_seam_before_retire_and_registration(
            tick, _commit_reviewer_repair
        )
        try:
            report = await tick.tick_project("demo")
        finally:
            tick._retire_non_actionable_repairs = original  # type: ignore[method-assign]
    finally:
        second_db.close()

    assert report.registered_repairs == ()
    assert report.delivered_repairs == ()
    assert acceptance.merger.ci_repair_wake("demo", a.merge_sha) is None
    assert delivery.calls == []

    rows_after = [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT * FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
    ]
    assert rows_after == rows_before
    assert int(acceptance.database.scalar("SELECT count(*) FROM events")) == (
        events_before
    )
    assert (
        acceptance.database.scalar(
            "SELECT state FROM ci_merge_ledger WHERE project_key = 'demo' "
            "AND merge_sha = ?",
            (a.merge_sha,),
        )
        == "corrected"
    )

    report2 = await tick.tick_project("demo")
    assert report2.registered_repairs == ()
    assert report2.retired_repairs == ()
    assert report2.delivered_repairs == ()


@dataclass
class ClaimingDeliveryPort:
    """A delivery double that drives the REAL claim -> dispatch ->
    mark-delivered sequence through ``CodexMerger`` -- structurally the
    same sequence ``codex_queue.CodexQueueDelivery.deliver_ci_repair``
    drives in production, simplified to skip the actual rpc invoke this
    test does not need. This is what actually exercises the INFRA-375
    fix to ``claim_ci_repair_delivery`` (the delivery-claim boundary),
    never bypassing it the way ``FakeDeliveryPort`` above does.

    ``raise_once`` names merge shas whose very next invocation raises
    immediately -- before any claim is even attempted -- modelling a
    crash between the durable registration write and the delivery
    follow-on effect (the review contract's "interrupted external
    action" case); it self-clears so a later retry proceeds normally.
    """

    merger: CodexMerger
    thread_id: str = "thr_stored"
    generation: int = 1
    raise_once: set[str] = field(default_factory=set)
    calls: list[str] = field(default_factory=list)
    claims_taken: list[str] = field(default_factory=list)
    dispatched: list[str] = field(default_factory=list)
    #: merge shas for which the claim attempt returned the typed
    #: :class:`StaleCiRepairClaim` result (INFRA-375 correction
    #: 183f12dd) -- distinct from an ordinary busy claim (``None``,
    #: recorded as ``not_claimable`` below), never conflated with it.
    stale_claims: list[str] = field(default_factory=list)

    async def deliver_ci_repair(self, project_key: str, wake: Any) -> DeliveryResult:
        self.calls.append(wake.merge_sha)
        if wake.merge_sha in self.raise_once:
            self.raise_once.discard(wake.merge_sha)
            raise RuntimeError("simulated crash before delivery")
        claim = self.merger.claim_ci_repair_delivery(project_key, wake.merge_sha)
        if isinstance(claim, StaleCiRepairClaim):
            self.stale_claims.append(wake.merge_sha)
            return DeliveryResult(delivered=False, reason="ci_repair_stale")
        if claim is None:
            return DeliveryResult(delivered=False, reason="not_claimable")
        token = claim
        self.claims_taken.append(wake.merge_sha)
        dispatch_key = f"ci-repair:{wake.merge_sha}"
        dispatched = self.merger.record_ci_repair_dispatch(
            project_key,
            wake.merge_sha,
            token=token,
            dispatch_key=dispatch_key,
            thread_id=self.thread_id,
            generation=self.generation,
        )
        if not dispatched:
            return DeliveryResult(delivered=False, reason="dispatch_failed")
        self.dispatched.append(wake.merge_sha)
        delivered = self.merger.mark_ci_repair_delivered(
            project_key,
            wake.merge_sha,
            thread_id=self.thread_id,
            generation=self.generation,
            token=token,
            dispatch_key=dispatch_key,
        )
        return DeliveryResult(
            delivered=delivered, reason="delivered" if delivered else "cas_miss"
        )


@pytest.mark.asyncio
async def test_duplicate_ticks_never_deliver_a_wake_a_concurrent_reviewer_repair_corrected(  # noqa: E501
    acceptance: Acceptance,
) -> None:
    """Required test (2): a wake validly registered while its ledger row
    was still genuinely 'failed' must still never reach external
    delivery once a concurrent reviewer repair corrects that exact
    identity before the delivery CLAIM commits -- proven through the
    REAL ``claim_ci_repair_delivery`` -> ``record_ci_repair_dispatch`` ->
    ``mark_ci_repair_delivered`` sequence (``ClaimingDeliveryPort``
    above), not a fake that bypasses it. Combines: an interrupted first
    delivery attempt, a competing reviewer repair, and duplicate ticks --
    proving at most one actionable wake/effect and zero stale external
    messages for A, while a genuinely independent sibling B still
    registers and, after its OWN interrupted attempt, delivers exactly
    once on replay.
    """

    _wire(acceptance)
    delivery = ClaimingDeliveryPort(merger=acceptance.merger)
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=acceptance.merger,
        delivery=delivery,
        ci_policy=lambda _project_key: "circleci",
        now=lambda: NOW,
    )

    a = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[a.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    delivery.raise_once.add(a.merge_sha)

    first = await tick.tick_project("demo")
    assert first.registered_repairs == (a.merge_sha,)
    assert first.delivered_repairs == ()
    wake_a = acceptance.merger.ci_repair_wake("demo", a.merge_sha)
    assert wake_a is not None
    assert wake_a.state == "pending"
    assert wake_a.claim_token is None  # the raise happened before any claim
    assert delivery.calls == [a.merge_sha]
    assert delivery.claims_taken == []

    # Snapshot A's own wake row and its aggregate's event count so the
    # upcoming stale delivery-claim attempt can be proven zero-write for
    # it specifically, whatever else the tick legitimately writes
    # elsewhere (the second connection's own reviewer-repair commit, or
    # this tick's own reconcile/settlement passes).
    wake_a_row_before = tuple(
        acceptance.database.execute(
            "SELECT * FROM ci_repair_wakes WHERE project_key = ? AND merge_sha = ?",
            ("demo", a.merge_sha),
        ).fetchone()
    )
    events_for_a_before = int(
        acceptance.database.scalar(
            "SELECT count(*) FROM events "
            "WHERE aggregate_type = 'ci_repair' AND aggregate_id = ?",
            (a.merge_sha,),
        )
    )

    second_db = Database.open(acceptance.root / "state.db")
    try:
        second_window = CiWindow(
            database=second_db,
            status=acceptance.ci,
            max_unresolved=2,
            now=lambda: NOW,
        )
        corrective = ProvenMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=99,
            candidate_sha="9" * 40,
            candidate_branch="feature/eng-9-repair",
            merge_sha="5" * 40,
            integration_branch="main",
            relation="reviewed_tree_equivalent",
        )

        def _commit_reviewer_repair() -> None:
            second_window.bind_reviewer_repair(
                "demo", failed_merge_sha=a.merge_sha, corrective=corrective
            )

        original = _install_seam_before_retire_and_registration(
            tick, _commit_reviewer_repair
        )
        try:
            second = await tick.tick_project("demo")
        finally:
            tick._retire_non_actionable_repairs = original  # type: ignore[method-assign]
    finally:
        second_db.close()

    # Duplicate tick 2: registration is skipped (the wake already
    # exists); the stale snapshot still names A, so this pass's own
    # retirement does not close it either -- but the delivery-CLAIM
    # boundary itself refuses: the ledger row is no longer 'failed', so
    # no claim, no dispatch receipt, no delivered CAS, zero stale
    # external messages. This is proven through the exact typed
    # ``StaleCiRepairClaim`` result (INFRA-375 correction 183f12dd),
    # never a bare ``None`` indistinguishable from ordinary contention.
    assert second.registered_repairs == ()
    assert second.delivered_repairs == ()
    assert delivery.claims_taken == []
    assert delivery.dispatched == []
    assert delivery.stale_claims == [a.merge_sha]
    wake_a_after = acceptance.merger.ci_repair_wake("demo", a.merge_sha)
    assert wake_a_after is not None
    assert wake_a_after.state == "pending"
    assert wake_a_after.dispatch_key is None

    # Zero-write for A specifically: byte-identical wake row (claim_token,
    # updated_at, everything) and an unchanged event count for its own
    # aggregate -- the stale claim attempt never touched it, and never
    # ran the expired-claim sweep as a side effect either (there was no
    # claim to expire here, but the row is untouched all the same).
    wake_a_row_after = tuple(
        acceptance.database.execute(
            "SELECT * FROM ci_repair_wakes WHERE project_key = ? AND merge_sha = ?",
            ("demo", a.merge_sha),
        ).fetchone()
    )
    assert wake_a_row_after == wake_a_row_before
    events_for_a_after = int(
        acceptance.database.scalar(
            "SELECT count(*) FROM events "
            "WHERE aggregate_type = 'ci_repair' AND aggregate_id = ?",
            (a.merge_sha,),
        )
    )
    assert events_for_a_after == events_for_a_before

    # The next ordinary tick converges: the now-stale wake is retired,
    # never delivered.
    third = await tick.tick_project("demo")
    assert third.retired_repairs == (a.merge_sha,)
    assert acceptance.merger.ci_repair_wake("demo", a.merge_sha).state == "retired"
    assert delivery.claims_taken == []  # A was never claimed, at any point

    # A genuinely independent sibling failure B is unaffected: it
    # registers, its own first delivery attempt is interrupted exactly
    # like A's was, and a later tick's replay delivers it exactly once.
    b = await acceptance.submit("ENG-10", sha="7" * 40, pr_number=21)
    acceptance.ci.results[b.merge_sha] = CiCheck(
        outcome="failure", reason="workflow build-test failed"
    )
    delivery.raise_once.add(b.merge_sha)

    fourth = await tick.tick_project("demo")
    assert fourth.registered_repairs == (b.merge_sha,)
    assert fourth.delivered_repairs == ()
    assert acceptance.merger.ci_repair_wake("demo", b.merge_sha).state == "pending"

    fifth = await tick.tick_project("demo")
    assert fifth.delivered_repairs == (b.merge_sha,)
    assert acceptance.merger.ci_repair_wake("demo", b.merge_sha).state == "delivered"
    assert delivery.claims_taken == [b.merge_sha]
    assert delivery.dispatched == [b.merge_sha]

    # Replay: a further tick makes no additional claim or dispatch.
    sixth = await tick.tick_project("demo")
    assert sixth.delivered_repairs == ()
    assert delivery.claims_taken == [b.merge_sha]
    assert delivery.dispatched == [b.merge_sha]


@dataclass
class _FakeGitHubTransport:
    """Minimal scripted ``GitHubTransport`` double for one queued response,
    so the real ``GitHubActionsClient``/``GitHubActionsStatusAdapter``
    parse a genuine check-runs payload end to end (INFRA-333 P2), rather
    than going through ``ScriptedStatusPort``'s pre-classified ``CiCheck``."""

    response: GitHubResponse

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> GitHubResponse:
        return self.response


@pytest.mark.asyncio
async def test_multi_authority_github_stale_conclusion_is_a_terminal_failure(
    acceptance: Acceptance,
) -> None:
    """INFRA-333 P2: GitHub's documented ``stale`` check-run conclusion
    must classify through the REAL adapter as a terminal failure -- never
    raise ``GitHubError`` -- and ``CiSettlementTick`` must settle it into
    exactly one failed ledger row and one registered repair, the same as
    any other required-authority failure."""

    transport = _FakeGitHubTransport(
        GitHubResponse(
            200,
            {
                "total_count": 1,
                "check_runs": [
                    {
                        "id": 55,
                        "name": "Hydrate",
                        "status": "completed",
                        "conclusion": "stale",
                        "html_url": "https://github.com/j-paterson/demo/actions/runs/55",
                        "head_sha": MULTI_MERGE_A,
                        "check_suite": {"id": 900},
                        "app": {"id": 15368, "slug": "github-actions"},
                    }
                ],
            },
        )
    )
    github_port = GitHubActionsStatusAdapter(GitHubActionsClient(transport=transport))
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _multi_authority_tick(acceptance, github_port, repairs, delivery)

    acceptance.window.record_merge(_proven_merge(MULTI_MERGE_A))
    acceptance.ci.results[MULTI_MERGE_A] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )

    report = await tick.tick_project("demo")

    assert report.failed == (MULTI_MERGE_A,)
    assert report.registered_repairs == (MULTI_MERGE_A,)
    assert report.observation_errors == ()
    ledger_rows = acceptance.database.execute(
        "SELECT merge_sha FROM ci_merge_ledger "
        "WHERE project_key = 'demo' AND state = 'failed'"
    ).fetchall()
    assert [row["merge_sha"] for row in ledger_rows] == [MULTI_MERGE_A]
    assert len(repairs.wakes) == 1
    assert repairs.wakes[("demo", MULTI_MERGE_A)] is not None
    packet = repairs.wakes[("demo", MULTI_MERGE_A)].packet
    assert "github_actions" in packet.evidence or "GitHub Actions" in packet.evidence


@pytest.mark.asyncio
async def test_multi_authority_github_nullable_identity_failure_is_terminal(
    acceptance: Acceptance,
) -> None:
    """INFRA-333 P1 correction: a completed GitHub Actions run with a
    NULL ``check_suite`` AND ``app`` (GitHub's REST schema documents both
    as required-but-nullable) must classify through the REAL adapter as
    a terminal failure -- never raise ``GitHubError`` -- and
    ``CiSettlementTick`` must settle it into exactly one failed ledger
    row and one registered, provider-tagged repair, the same as any
    other required-authority failure."""

    transport = _FakeGitHubTransport(
        GitHubResponse(
            200,
            {
                "total_count": 1,
                "check_runs": [
                    {
                        "id": 66,
                        "name": "Integration",
                        "status": "completed",
                        "conclusion": "failure",
                        "html_url": "https://github.com/j-paterson/demo/actions/runs/66",
                        "head_sha": MULTI_MERGE_A,
                        "check_suite": None,
                        "app": None,
                    }
                ],
            },
        )
    )
    github_port = GitHubActionsStatusAdapter(GitHubActionsClient(transport=transport))
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _multi_authority_tick(acceptance, github_port, repairs, delivery)

    acceptance.window.record_merge(_proven_merge(MULTI_MERGE_A))
    acceptance.ci.results[MULTI_MERGE_A] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )

    report = await tick.tick_project("demo")

    assert report.failed == (MULTI_MERGE_A,)
    assert report.registered_repairs == (MULTI_MERGE_A,)
    assert report.observation_errors == ()
    ledger_rows = acceptance.database.execute(
        "SELECT merge_sha FROM ci_merge_ledger "
        "WHERE project_key = 'demo' AND state = 'failed'"
    ).fetchall()
    assert [row["merge_sha"] for row in ledger_rows] == [MULTI_MERGE_A]
    assert len(repairs.wakes) == 1
    assert repairs.wakes[("demo", MULTI_MERGE_A)] is not None
    packet = repairs.wakes[("demo", MULTI_MERGE_A)].packet
    assert "github_actions" in packet.evidence or "GitHub Actions" in packet.evidence
    assert "Integration" in packet.evidence


# --- INFRA-446: a cancelled-only failure is re-classified, not repaired ---

_CANCELLED_REASON = "workflow Preview Deployment (Platform) canceled"
_CANCELLED_EVIDENCE = (
    "pipeline 27676 (1fef9652-07d8-4c68-b7bb-040c1d6a283c) workflow "
    "Preview Deployment (Platform) canceled",
    "job Approve Reset Preview DB (294175) canceled",
    "job Update Platform Preview Deployment (294181) canceled",
)
_RECLASSIFIED_REASON = "no workflow failed (1 canceled without a failed job)"


def _issue_state(acceptance: Acceptance, issue_id: str = "ENG-9") -> str:
    return str(
        acceptance.database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (issue_id,)
        ).fetchone()["state"]
    )


def _effect_state(acceptance: Acceptance, effect_id: str) -> str | None:
    row = acceptance.database.execute(
        "SELECT state FROM external_effects WHERE effect_id = ?", (effect_id,)
    ).fetchone()
    return None if row is None else str(row["state"])


def _ledger_row(acceptance: Acceptance, merge_sha: str) -> Any:
    return acceptance.database.execute(
        "SELECT state, reason, packet_json FROM ci_merge_ledger "
        "WHERE project_key = 'demo' AND merge_sha = ?",
        (merge_sha,),
    ).fetchone()


async def _record_cancelled_failure(
    acceptance: Acceptance,
    tick: CiSettlementTick,
    delivery: FakeDeliveryPort,
    *,
    reason: str = _CANCELLED_REASON,
    evidence: tuple[str, ...] = _CANCELLED_EVIDENCE,
) -> Any:
    """Land a real merge and drive the tick that records it as failed --
    the exact durable shape the live pr2-reboot rows are in."""

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason=reason, evidence=evidence
    )
    delivery.ready.add(outcome.merge_sha)
    report = await tick.tick_project("demo")
    assert report.failed == (outcome.merge_sha,)
    assert _ledger_row(acceptance, outcome.merge_sha)["state"] == "failed"
    return outcome


@pytest.mark.asyncio
async def test_cancelled_only_failure_is_reclassified_and_the_review_settles(
    acceptance: Acceptance,
) -> None:
    """A failed row whose reason names a CANCELLATION, re-read green, is
    resolved by the ordinary ``ci-settle`` pass: no new command, the
    repair wake retires, and the merged review settles on the same tick."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)

    # The classifier fix (INFRA-446) now reads the same pipeline as a
    # non-failure: nothing in it ever ran to a failing verdict.
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success",
        reason=_RECLASSIFIED_REASON,
        evidence=(
            "pipeline 27676 (1fef9652-07d8-4c68-b7bb-040c1d6a283c) workflow "
            "Preview Deployment (Platform) canceled without a failed job",
        ),
    )

    report = await tick.tick_project("demo")

    assert report.reclassified_failures == (outcome.merge_sha,)
    assert report.reclassification_refusals == ()
    assert report.failed == ()
    row = _ledger_row(acceptance, outcome.merge_sha)
    assert row["state"] == "resolved"
    assert row["reason"] == _RECLASSIFIED_REASON
    # The stored packet is deliberately kept: it is the durable record of
    # what was once claimed, and every reader of it is state-scoped.
    assert row["packet_json"] is not None
    assert repairs.wakes[("demo", outcome.merge_sha)].state == "retired"
    assert report.settled_reviews == (outcome.review_id,)
    [event] = acceptance.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'ci_window.stopped_failure_reclassified' "
        "AND aggregate_id = ?",
        (outcome.merge_sha,),
    ).fetchall()
    assert json.loads(str(event["payload_json"]))["reason"] == _RECLASSIFIED_REASON

    # Replay: a second tick re-reads nothing and writes nothing.
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")
    calls_before = len(acceptance.ci.calls)
    replay = await tick.tick_project("demo")
    assert replay.reclassified_failures == ()
    assert replay.reclassification_refusals == ()
    assert acceptance.ci.calls[calls_before:] == []
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_reclassification_restores_an_escalated_builder_correction(
    acceptance: Acceptance,
) -> None:
    """The live pr2-reboot shape: the false failure already reached the
    Builder as a ``ci_failure`` correction. Re-classifying it resolves the
    ledger row, restores the founding review and its issue, and resolves
    that correction through the existing recovery path -- one transaction."""

    _wire(acceptance)
    # The acceptance harness wires a recording lead double with no
    # transactional ``deliver_in``; the escalation this test undoes is
    # exactly the one that writes a REAL ``lead_corrections`` row, so the
    # real outbox is wired here and the correction is a production row.
    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)

    with acceptance.database.transaction() as connection:
        record, correction = acceptance.service.escalate_ci_failure_in(
            connection,
            "demo",
            outcome.merge_sha,
            reason="the preview workflow was canceled by the next merge",
        )
    assert record.state == "qa_rejected"
    assert correction.state == "pending"
    assert (
        acceptance.database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'"
        ).fetchone()["state"]
        == "in_development"
    )

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason=_RECLASSIFIED_REASON
    )

    report = await tick.tick_project("demo")

    assert report.reclassified_failures == (outcome.merge_sha,)
    assert _ledger_row(acceptance, outcome.merge_sha)["state"] == "resolved"
    review_row = acceptance.database.execute(
        "SELECT state, merge_sha, projection_json FROM reviews "
        "WHERE review_id = ?",
        (outcome.review_id,),
    ).fetchone()
    # Restored to 'merged' under its ORIGINAL merge sha, then settled by
    # the ordinary CI settlement on the same tick.
    assert review_row["merge_sha"] == outcome.merge_sha
    assert report.settled_reviews == (outcome.review_id,)
    # Critique F4: escalation wrote ``after_rejection`` onto the review
    # row, so the restore must write ``after_merge`` back -- a 'merged'
    # review carrying "In Development" is what
    # ``_reconstruct_missing_after_merge_intents`` would later project.
    assert json.loads(str(review_row["projection_json"]))["status"] == "Done"
    assert (
        acceptance.database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction.correction_id,),
        ).fetchone()["state"]
        == "resolved"
    )
    # Critique F5: the exact inverse. Escalation moved this issue out of
    # 'done' (a merged, accepted issue -- the live 1ALL-3316 shape) and
    # recorded that in its own event, so the restore returns it there
    # rather than making it re-earn its acceptance.
    assert _issue_state(acceptance) == "done"
    resolved = acceptance.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'lead_correction.resolved' AND aggregate_id = ?",
        (correction.correction_id,),
    ).fetchall()
    assert [
        json.loads(str(row["payload_json"]))["resolution_reason"]
        for row in resolved
    ] == ["ci_cancelled_reclassified"]
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'review.ci_reclassified' AND aggregate_id = ?",
            (outcome.review_id,),
        )
        == 1
    )

    # Critique F1: the restored issue's Linear intent is journaled here
    # and executed by the recovery sweep the review contract names. That
    # sweep used to COMPLETE this effect without ever handing its target
    # to the projector -- the queue read post_merge_acceptance while
    # Linear kept the escalation's "In Development", and only a hand
    # repair in Linear could close it.
    effect_id = f"linear:ENG-9:ci-reclassified:{outcome.review_id}"
    assert _effect_state(acceptance, effect_id) == "pending"

    replayed = await acceptance.service.reconcile_returned_projections("demo")

    assert effect_id in replayed
    assert effect_id in acceptance.linear.effect_ids
    assert ("ENG-9", "Done", "operator") in acceptance.linear.targets
    assert _effect_state(acceptance, effect_id) == "completed"

    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")
    replay = await tick.tick_project("demo")
    assert replay.reclassified_failures == ()
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_an_escalation_with_no_recorded_prior_state_restores_to_acceptance(
    acceptance: Acceptance,
) -> None:
    """Critique F5, the other half: every ``review.ci_escalated`` event
    journaled BEFORE the prior state was recorded carries no such key,
    and those escalations are exactly the live backlog this repairs. They
    restore to ``post_merge_acceptance`` -- the state a proven merge
    lands in, outside every dispatchable filter (so the issue is never
    re-seated as new development work), and the one post-merge state
    whose forward path re-derives its own verdict from the issue's
    acceptance predicates instead of assuming one."""

    _wire(acceptance)
    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)

    with acceptance.database.transaction() as connection:
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="preview canceled"
        )
    assert _issue_state(acceptance) == "in_development"
    row = acceptance.database.execute(
        "SELECT sequence, payload_json FROM events WHERE event_type = "
        "'review.ci_escalated' AND aggregate_id = ?",
        (outcome.review_id,),
    ).fetchone()
    payload = json.loads(str(row["payload_json"]))
    assert payload.pop("prior_issue_state") == "done"
    acceptance.database.execute(
        "UPDATE events SET payload_json = ? WHERE sequence = ?",
        (json.dumps(payload, sort_keys=True), int(row["sequence"])),
    )

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason=_RECLASSIFIED_REASON
    )
    report = await tick.tick_project("demo")

    assert report.reclassified_failures == (outcome.merge_sha,)
    assert _issue_state(acceptance) == "post_merge_acceptance"


@pytest.mark.asyncio
async def test_a_cancelled_workflow_with_a_failed_job_is_never_reclassified(
    acceptance: Acceptance,
) -> None:
    """Same cancelled-shaped reason, but the pipeline carried a job that
    genuinely failed: the fresh authority read still says failure, so the
    row keeps its failed state, its packet and its repair wake, and the
    refusal is reported with its typed code."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)
    before = _ledger_row(acceptance, outcome.merge_sha)
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    # merge a7f91c6c's real shape: the cancelled preview workflow carried
    # "Update Platform Preview Deployment (293648) failed".
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure",
        reason=_CANCELLED_REASON,
        evidence=("job Update Platform Preview Deployment (293648) failed",),
    )

    report = await tick.tick_project("demo")

    assert report.reclassified_failures == ()
    assert report.reclassification_refusals == (
        (outcome.merge_sha, "verdict_not_success"),
    )
    assert report.failed == (outcome.merge_sha,)
    after = _ledger_row(acceptance, outcome.merge_sha)
    assert (after["state"], after["reason"], after["packet_json"]) == (
        before["state"],
        before["reason"],
        before["packet_json"],
    )
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert repairs.wakes[("demo", outcome.merge_sha)].state == "delivered"


@pytest.mark.asyncio
async def test_an_ordinary_failed_row_is_never_re_read_or_reclassified(
    acceptance: Acceptance,
) -> None:
    """A failure that never named a cancellation is not even a candidate:
    no provider is re-read for it, and the ordinary repair path owns it."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome = await _record_cancelled_failure(
        acceptance, tick, delivery, reason="workflow build-test failed"
    )
    calls_before = len(acceptance.ci.calls)

    report = await tick.tick_project("demo")

    assert report.reclassified_failures == ()
    assert report.reclassification_refusals == ()
    assert report.failed == (outcome.merge_sha,)
    # Zero CI calls: a stored failure short-circuits the reconciliation
    # and the cancelled-shaped filter excluded this row locally.
    assert acceptance.ci.calls[calls_before:] == []
    assert _ledger_row(acceptance, outcome.merge_sha)["state"] == "failed"


@pytest.mark.asyncio
async def test_an_already_consumed_escalation_still_frees_the_ledger_row(
    acceptance: Acceptance,
) -> None:
    """The live pr2-reboot shape one step later: the Builder had already
    delivered a replacement for the false failure, so the correction is
    resolved and the founding review stays qa_rejected -- that path owns
    them. The stale ``failed`` row it left behind is still what occupies
    the unresolved-merge window, so it resolves here and nothing else
    moves."""

    _wire(acceptance)
    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="preview canceled"
        )
    # Whatever consumed the escalation left the correction resolved.
    acceptance.database.execute(
        "UPDATE lead_corrections SET state = 'resolved' WHERE correction_id = ?",
        (correction.correction_id,),
    )
    issue_before = acceptance.database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'"
    ).fetchone()["state"]

    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason=_RECLASSIFIED_REASON
    )
    report = await tick.tick_project("demo")

    assert report.reclassified_failures == (outcome.merge_sha,)
    assert report.reclassification_refusals == ()
    assert _ledger_row(acceptance, outcome.merge_sha)["state"] == "resolved"
    # The consumed escalation's own review and issue are untouched.
    assert (
        acceptance.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()["state"]
        == "qa_rejected"
    )
    assert (
        acceptance.database.execute(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'"
        ).fetchone()["state"]
        == issue_before
    )
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'review.ci_reclassified'"
        )
        == 0
    )


# --- INFRA-446 critique F2: the false failure a newer head already cleared ---

_FAILED_JOB_EVIDENCE = (
    "pipeline 27526 (44f5b177-e445-41e6-abec-38b474375b59) workflow "
    "Preview Deployment (Platform) canceled",
    "job Approve Reset Preview DB (293650) canceled",
    "job Update Platform Preview Deployment (293648) failed",
)


_SUCCESSOR_SHA = "9" * 40


def _supersede(acceptance: Acceptance, merge_sha: str) -> None:
    """Leave the ledger in the exact durable shape
    ``CiWindow._supersede_failed_item`` leaves it in: a newer head on the
    same branch resolved green, and the false failure became
    ``corrected`` with its ``successful_successor`` binding, its
    supersession reason and its failure packet all RETAINED. That pass
    runs at the top of ``reconcile_at_intake``, i.e. at every candidate
    intake, so on the live database it usually reaches a false failure
    before the ``ci-settle`` cadence does."""

    successor = dict(
        acceptance.database.execute(
            "SELECT * FROM ci_merge_ledger WHERE merge_sha = ?", (merge_sha,)
        ).fetchone()
    )
    successor.update(
        merge_sha=_SUCCESSOR_SHA,
        state="resolved",
        reason="all workflows succeeded",
        packet_json=None,
        correction_json=None,
    )
    columns = ", ".join(successor)
    acceptance.database.execute(
        f"INSERT INTO ci_merge_ledger ({columns}) VALUES "
        f"({', '.join('?' for _ in successor)})",
        tuple(successor.values()),
    )
    acceptance.database.execute(
        "UPDATE ci_merge_ledger SET state = 'corrected', reason = ?, "
        "correction_json = ? WHERE merge_sha = ?",
        (
            f"superseded by newer integration head {_SUCCESSOR_SHA}",
            json.dumps(
                {"kind": "successful_successor", "merge_sha": _SUCCESSOR_SHA},
                sort_keys=True,
                separators=(",", ":"),
            ),
            merge_sha,
        ),
    )


async def _escalated_and_superseded(
    acceptance: Acceptance, tick: CiSettlementTick, delivery: FakeDeliveryPort,
    *, evidence: tuple[str, ...] = _CANCELLED_EVIDENCE,
) -> tuple[Any, str]:
    """The live pr2-reboot backlog shape: ledger ``corrected``, review
    ``qa_rejected``, issue ``in_development``, ``ci_failure`` correction
    outstanding, and nothing left that can clear any of it."""

    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    outcome = await _record_cancelled_failure(
        acceptance, tick, delivery, evidence=evidence
    )
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="preview canceled"
        )
    _supersede(acceptance, outcome.merge_sha)
    return outcome, correction.correction_id


@pytest.mark.asyncio
async def test_a_superseded_false_failure_still_releases_its_builder(
    acceptance: Acceptance,
) -> None:
    """Critique F2. ``_supersede_failure_with_newer_head`` clears the
    LEDGER row as soon as the next merge lands on the branch, so the
    ``failed``-row pass can never reach it -- yet the escalation it
    raised is still live, and nothing else in the system retires it. The
    escalation is undone from the retained failure packet, which records
    the exact job-level snapshot the classification was made from. The
    ledger row is not touched: ``corrected`` already means "not
    blocking", and no provider is read for it at all."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome, correction_id = await _escalated_and_superseded(
        acceptance, tick, delivery
    )
    before = _ledger_row(acceptance, outcome.merge_sha)
    calls_before = len(acceptance.ci.calls)

    report = await tick.tick_project("demo")

    assert report.restored_escalations == (outcome.merge_sha,)
    assert report.reclassified_failures == ()
    assert report.reclassification_refusals == ()
    # Not one provider read: the proof is the packet the failure wrote.
    assert acceptance.ci.calls[calls_before:] == []
    after = _ledger_row(acceptance, outcome.merge_sha)
    assert (after["state"], after["reason"], after["packet_json"]) == (
        before["state"],
        before["reason"],
        before["packet_json"],
    )
    assert (
        acceptance.database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["state"]
        == "resolved"
    )
    assert _issue_state(acceptance) == "done"
    assert (
        _effect_state(
            acceptance, f"linear:ENG-9:ci-reclassified:{outcome.review_id}"
        )
        == "pending"
    )
    assert report.settled_reviews == (outcome.review_id,)

    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")
    replay = await tick.tick_project("demo")
    assert replay.restored_escalations == ()
    assert replay.reclassification_refusals == ()
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_a_superseded_row_whose_packet_names_a_failed_job_is_untouched(
    acceptance: Acceptance,
) -> None:
    """The negative case, and the only thing separating a false failure
    from a real one once the ledger row is gone: the live a7f91c6c shape,
    whose cancelled workflow carried ``Update Platform Preview Deployment
    (293648) failed``. It is not a candidate at all -- the Builder is
    still owed that correction."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome, correction_id = await _escalated_and_superseded(
        acceptance, tick, delivery, evidence=_FAILED_JOB_EVIDENCE
    )
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    report = await tick.tick_project("demo")

    assert report.restored_escalations == ()
    assert report.reclassification_refusals == ()
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert (
        acceptance.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?",
            (outcome.review_id,),
        ).fetchone()["state"]
        == "qa_rejected"
    )
    assert (
        acceptance.database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["state"]
        == "pending"
    )
    assert _issue_state(acceptance) == "in_development"


# --- INFRA-446 critique F7: the three untested refusals -------------------


def _assert_nothing_moved(
    acceptance: Acceptance,
    merge_sha: str,
    correction_id: str,
    events_before: int,
) -> None:
    """Every refusal in ``_restore_stopped_ci_escalation_in`` is raised
    inside the caller's transaction, so its rollback must leave the
    ledger row, the review, the issue and the correction exactly as they
    were -- and no event behind."""

    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert _ledger_row(acceptance, merge_sha)["state"] == "failed"
    assert (
        acceptance.database.execute(
            "SELECT state FROM lead_corrections WHERE correction_id = ?",
            (correction_id,),
        ).fetchone()["state"]
        == "pending"
    )


@pytest.mark.asyncio
async def test_two_escalations_for_one_merge_sha_refuse_ambiguous(
    acceptance: Acceptance,
) -> None:
    """``ambiguous_escalation``: an aggregate or stacked merge can carry
    more than one merged review for one merge sha, and escalation picks
    "the newest MERGED review for origin_sha" -- so a second one can
    escalate the same merge after the first went ``qa_rejected``. Which
    review to restore is then genuinely unknown, and it is never guessed
    at."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="preview canceled"
        )
    correction_id = correction.correction_id
    # A second review of the same merge, escalated for the same sha.
    twin = dict(
        acceptance.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()
    )
    twin["review_id"] = f"{outcome.review_id}:twin"
    columns = ", ".join(twin)
    acceptance.database.execute(
        f"INSERT INTO reviews ({columns}) VALUES "
        f"({', '.join('?' for _ in twin)})",
        tuple(twin.values()),
    )
    with acceptance.database.transaction() as connection:
        acceptance.events.append(
            connection,
            EventInput(
                event_type="review.ci_escalated",
                aggregate_type="review",
                aggregate_id=twin["review_id"],
                payload={
                    "issue_id": "ENG-9",
                    "merge_sha": outcome.merge_sha,
                    "reason": "preview canceled",
                },
            ),
        )
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason=_RECLASSIFIED_REASON
    )
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    report = await tick.tick_project("demo")

    assert report.reclassified_failures == ()
    assert report.reclassification_refusals == (
        (outcome.merge_sha, "ambiguous_escalation"),
    )
    _assert_nothing_moved(
        acceptance, outcome.merge_sha, correction_id, events_before
    )


@pytest.mark.asyncio
async def test_two_outstanding_ci_corrections_refuse_ambiguous(
    acceptance: Acceptance,
) -> None:
    """``ambiguous_correction``: ``deliver_in`` dedups only on a PENDING
    row, so once the Builder acknowledges the first correction a second
    escalation delivers another. Resolving one of two by picking it would
    leave the Builder holding an invisible obligation."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="preview canceled"
        )
    acceptance.database.execute(
        "UPDATE lead_corrections SET state = 'acknowledged' "
        "WHERE correction_id = ?",
        (correction.correction_id,),
    )
    with acceptance.database.transaction() as connection:
        outbox.deliver_in(
            connection,
            "ENG-9",
            (
                CorrectionPacket(
                    severity="Critical",
                    repository=REPOSITORY,
                    branch="feature/eng-9",
                    pr_number=2,
                    reviewed_sha=GOOD,
                    evidence="a second cancelled preview",
                    acceptance_criterion="CircleCI workflows succeed",
                    required_correction="deliver a corrected candidate",
                    required_tests=("CircleCI: re-run the workflow",),
                ),
            ),
            source="ci_failure",
        )
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason=_RECLASSIFIED_REASON
    )
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    report = await tick.tick_project("demo")

    assert report.reclassified_failures == ()
    assert report.reclassification_refusals == (
        (outcome.merge_sha, "ambiguous_correction"),
    )
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert _ledger_row(acceptance, outcome.merge_sha)["state"] == "failed"
    assert [
        str(row["state"])
        for row in acceptance.database.execute(
            "SELECT state FROM lead_corrections WHERE issue_id = 'ENG-9' "
            "AND source = 'ci_failure' ORDER BY rowid"
        ).fetchall()
    ] == ["acknowledged", "pending"]


@pytest.mark.asyncio
async def test_a_review_moved_out_of_qa_rejected_refuses_not_restorable(
    acceptance: Acceptance,
) -> None:
    """``escalation_not_restorable``: the load-bearing one. A Builder who
    already submitted a rework has moved the review out of
    ``qa_rejected`` while the correction is still outstanding -- the
    escalation is live but is no longer where escalation left it, and
    that contradiction is never resolved by guessing."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    outcome = await _record_cancelled_failure(acceptance, tick, delivery)
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="preview canceled"
        )
    correction_id = correction.correction_id
    acceptance.database.execute(
        "UPDATE reviews SET state = 'superseded' WHERE review_id = ?",
        (outcome.review_id,),
    )
    acceptance.ci.results[outcome.merge_sha] = CiCheck(
        outcome="success", reason=_RECLASSIFIED_REASON
    )
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    report = await tick.tick_project("demo")

    assert report.reclassified_failures == ()
    assert report.reclassification_refusals == (
        (outcome.merge_sha, "escalation_not_restorable"),
    )
    _assert_nothing_moved(
        acceptance, outcome.merge_sha, correction_id, events_before
    )
    assert (
        acceptance.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?",
            (outcome.review_id,),
        ).fetchone()["state"]
        == "superseded"
    )



# --- INFRA-470: a Done issue's leftover ci_failure correction ---------------

_GENUINE_FAILURE_REASON = "workflow Preview Deployment (Platform) failed"


def _correction_row(acceptance: Acceptance, correction_id: str) -> Any:
    return acceptance.database.execute(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()


def _resolved_payloads(acceptance: Acceptance, correction_id: str) -> list[Any]:
    return [
        json.loads(str(row["payload_json"]))
        for row in acceptance.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'lead_correction.resolved' AND aggregate_id = ?",
            (correction_id,),
        ).fetchall()
    ]


async def _acknowledged_ci_correction(
    acceptance: Acceptance,
    tick: CiSettlementTick,
    delivery: FakeDeliveryPort,
    *,
    reserve: bool = False,
) -> tuple[Any, Any]:
    """The live pr2-reboot shape (1ALL-3358, 1ALL-3360): a merge whose
    preview job genuinely failed, escalated to the Builder as a
    ``ci_failure`` correction the Builder acknowledged and, with
    ``reserve``, reserved for a replacement candidate it never
    submitted. The review is ``qa_rejected``; the issue is back in
    ``in_development``; the ledger row is still ``failed``."""

    from hermes_orchestrator.lead_outbox import reserve_correction_binding_in

    outbox = LeadCorrectionOutbox(
        database=acceptance.database,
        events=acceptance.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
    )
    acceptance.service._lead = outbox
    outcome = await _record_cancelled_failure(
        acceptance,
        tick,
        delivery,
        reason=_GENUINE_FAILURE_REASON,
        evidence=_FAILED_JOB_EVIDENCE,
    )
    with acceptance.database.transaction() as connection:
        _record, correction = acceptance.service.escalate_ci_failure_in(
            connection, "demo", outcome.merge_sha, reason="preview job failed"
        )
    correction = outbox.acknowledge(
        correction.correction_id,
        observed_count=1,
        payload_sha256=correction.payload_sha256,
    )
    if reserve:
        with acceptance.database.transaction() as connection:
            reserve_correction_binding_in(
                connection,
                acceptance.events,
                binding={
                    "correctionId": correction.correction_id,
                    "reviewedSha": correction.reviewed_sha,
                    "payloadSha256": correction.payload_sha256,
                    "projectKey": "demo",
                    "issueId": "ENG-9",
                    "branch": correction.branch,
                    "replacementCandidateSha": "7" * 40,
                },
                candidate_sha="7" * 40,
                replacement_event_id="replacement-never-submitted",
                now=NOW,
            )
    assert correction.state == "acknowledged"
    assert _issue_state(acceptance) == "in_development"
    return outcome, correction


def _complete(acceptance: Acceptance) -> None:
    acceptance.queue.complete(
        "ENG-9",
        reason="Candidate merged but the issue lifecycle never advanced",
        evidence="merge commit on the integration branch",
    )
    assert _issue_state(acceptance) == "done"


@pytest.mark.asyncio
@pytest.mark.parametrize("done_via", ["queue_complete", "historical_done_row"])
async def test_a_done_issues_acknowledged_ci_correction_retires_issue_terminal(
    acceptance: Acceptance, done_via: str
) -> None:
    """INFRA-470, the live shape: the failure was superseded by a newer
    head (ledger ``corrected``), then the issue went done. The correction
    resolves with reason ``issue_terminal``, the never-submitted
    replacement's reservation is released, and nothing else is touched.
    A replay writes nothing.

    INFRA-596: both paths run the ONE shared resolver
    (``lead_outbox.resolve_corrections_for_issue_done_in``). Through the
    operator's ``queue.complete`` the Done write itself resolves it, so
    the ``ci-settle`` pass retires nothing; a done row written before
    INFRA-596 (``historical_done_row``) is retired by ``ci-settle``."""

    from hermes_orchestrator.lead_outbox import active_correction_reservation_in

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome, correction = await _acknowledged_ci_correction(
        acceptance, tick, delivery, reserve=True
    )
    _supersede(acceptance, outcome.merge_sha)
    if done_via == "queue_complete":
        _complete(acceptance)
    else:
        acceptance.database.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-9'"
        )
    ledger_before = tuple(_ledger_row(acceptance, outcome.merge_sha))

    report = await tick.tick_project("demo")

    assert _correction_row(acceptance, correction.correction_id)["state"] == (
        "resolved"
    )
    assert report.retired_corrections == (
        () if done_via == "queue_complete" else (correction.correction_id,)
    )
    assert report.correction_holds == ()
    [payload] = _resolved_payloads(acceptance, correction.correction_id)
    assert payload["resolution_reason"] == "issue_terminal"
    assert payload["corrective_merge_sha"] == outcome.merge_sha
    assert payload["custody_id"] == f"issue-terminal:{outcome.merge_sha}"
    assert payload["predecessor_state"] == "acknowledged"
    assert (
        active_correction_reservation_in(
            acceptance.database,
            project_key="demo",
            correction_id=correction.correction_id,
        )
        is None
    )
    # Zero rework and nothing reopened: the review, the issue and the
    # ledger stay exactly where the operator's Done left them.
    assert _issue_state(acceptance) == "done"
    assert (
        acceptance.database.execute(
            "SELECT state FROM reviews WHERE review_id = ?", (outcome.review_id,)
        ).fetchone()["state"]
        == "qa_rejected"
    )
    assert tuple(_ledger_row(acceptance, outcome.merge_sha)) == ledger_before
    assert report.restored_escalations == ()
    assert report.reclassification_refusals == ()

    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")
    replay = await tick.tick_project("demo")
    assert replay.retired_corrections == ()
    assert replay.correction_holds == ()
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_a_ci_correction_on_an_in_development_issue_is_untouched(
    acceptance: Acceptance,
) -> None:
    """The live 1ALL-3538 / 1ALL-3567 shape: the same superseded,
    acknowledged correction, but the issue is still ``in_development``.
    The Builder is still owed it, so nothing moves."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome, correction = await _acknowledged_ci_correction(
        acceptance, tick, delivery
    )
    _supersede(acceptance, outcome.merge_sha)
    events_before = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    report = await tick.tick_project("demo")

    assert _correction_row(acceptance, correction.correction_id)["state"] == (
        "acknowledged"
    )
    assert _resolved_payloads(acceptance, correction.correction_id) == []
    assert _issue_state(acceptance) == "in_development"
    assert acceptance.database.scalar("SELECT COUNT(*) FROM events") == events_before
    assert report.retired_corrections == ()
    assert report.correction_holds == ()


@pytest.mark.asyncio
async def test_a_done_issue_whose_ci_failure_is_still_current_keeps_its_correction(
    acceptance: Acceptance,
) -> None:
    """The guard: the issue is ``done``, but the merge that escalated it
    is still ``failed`` in the ledger -- its failure is the latest verdict
    for that head. The correction is kept, reported
    ``ci_failure_current``, with zero writes. The hold clears itself: once
    a newer head supersedes the row, the next pass retires it."""

    _wire(acceptance)
    repairs = FakeCiRepairPort()
    delivery = FakeDeliveryPort()
    tick = _tick(acceptance, repairs, delivery)
    outcome, correction = await _acknowledged_ci_correction(
        acceptance, tick, delivery
    )
    _complete(acceptance)
    assert _ledger_row(acceptance, outcome.merge_sha)["state"] == "failed"
    corrections_before = acceptance.database.scalar(
        "SELECT COUNT(*) FROM events WHERE aggregate_type = 'lead_correction'"
    )

    report = await tick.tick_project("demo")

    assert _correction_row(acceptance, correction.correction_id)["state"] == (
        "acknowledged"
    )
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE aggregate_type = 'lead_correction'"
        )
        == corrections_before
    )
    assert report.retired_corrections == ()
    assert report.correction_holds == (
        (correction.correction_id, "ci_failure_current"),
    )

    _supersede(acceptance, outcome.merge_sha)
    cleared = await tick.tick_project("demo")

    assert _correction_row(acceptance, correction.correction_id)["state"] == (
        "resolved"
    )
    assert cleared.retired_corrections == (correction.correction_id,)
    assert cleared.correction_holds == ()
