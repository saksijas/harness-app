"""INFRA-403: ``merge-reconcile --resolve`` is the by-hand run of the
settle path's own convergence step (``ReviewService._converge_merge_effect``).

The live shape (2026-09-20, INFRA-388/372/313): the approved candidate's
merge call died client-side, GitHub completed the merge minutes later,
and an older runtime parked the review ``reconciliation_required`` with a
``failed`` settlement over an effect row stuck ``attempted``. The current
runtime never parks (see ``tests/test_merge_convergence.py``); this file
covers the backup command, including reopening such legacy-parked rows.

Every test drives the real CLI entry point (``cli.main`` ->
``merge-reconcile --resolve`` / ``merge-settle``) over a real migrated
SQLite database, the real ``ReviewService``, settlement ledger and
merge-effect journal, and the REAL ``GitHubClient`` over a stateful fake
transport. Every test counts the merge calls.
"""

from __future__ import annotations

import asyncio
import json
import threading
import types
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.acceptance import AcceptanceGates
from hermes_orchestrator.ci_window import CiWindow
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.github import (
    MERGE_OUTCOME_WAIT_SECONDS,
    GitHubClient,
    GitHubResponse,
    MergeEffectJournal,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.merge import IntegrationMerge
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.settlement import MergeSettlements
from tests.integration.test_codex_merge_acceptance import (
    NOW,
    PROJECTS,
    REPOSITORY,
    Acceptance,
    merge_sha_for,
)
from tests.test_cli import base_arguments, invoke
from tests.test_github import Clock, pull_payload
from tests.test_settlement import verdict_for

ISSUE = "ENG-403"
PR = 4031
BRANCH = "feature/eng-403"
REVIEWED = "a403".ljust(40, "1")
MOVED_HEAD = "b403".ljust(40, "2")
COMBINED = "c403".ljust(40, "3")
COMBINED_MERGE = merge_sha_for(COMBINED)
MERGE = merge_sha_for(REVIEWED)
EVENT = "evt-1"
REVIEW = f"review:demo:{EVENT}"
EFFECT = f"merge:{REVIEW}"
PULL_PATH = f"/repos/{REPOSITORY}/pulls/{PR}"

SNAPSHOT_TABLES = (
    "github_merge_effects",
    "github_merge_effect_inclusions",
    "reviews",
    "merge_settlements",
    "wake_deliveries",
    "ci_merge_ledger",
)


def payload_for(**overrides: Any) -> dict[str, Any]:
    payload = pull_payload(number=PR)
    payload["head"] = {
        "sha": REVIEWED,
        "ref": BRANCH,
        "repo": {"full_name": REPOSITORY},
    }
    payload.update(overrides)
    return payload


def merged_payload(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "state": "closed",
        "merged": True,
        "mergeable": None,
        "merge_commit_sha": MERGE,
    }
    fields.update(overrides)
    return payload_for(**fields)


@dataclass
class PullStateTransport:
    """A stateful GitHub transport: GETs serve the pull request's CURRENT
    payload, PUTs run a queued behavior. ``"merge"`` lands the merge (the
    payload becomes merged at ``MERGE``); an ``Exception`` models a
    transport failure with an unknown outcome; a ``GitHubResponse`` is
    returned verbatim; a callable is invoked with the transport and
    returns the response."""

    pull: dict[str, Any] = field(default_factory=payload_for)
    pull_path: str = PULL_PATH
    expected_sha: str = REVIEWED
    merge_sha: str = MERGE
    puts: list[Any] = field(default_factory=list)
    gets: list[Any] = field(default_factory=list)
    calls: list[tuple[str, str]] = field(default_factory=list)
    after_get: Callable[[], None] | None = None

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Any = None,
        body: Any = None,
    ) -> GitHubResponse:
        del query
        self.calls.append((method, path))
        if method == "GET" and path == self.pull_path:
            item = self.gets.pop(0) if self.gets else GitHubResponse(200, self.pull)
            if isinstance(item, Exception):
                raise item
            response = (
                item if isinstance(item, GitHubResponse) else GitHubResponse(200, item)
            )
            hook, self.after_get = self.after_get, None
            if hook is not None:
                hook()
            return response
        if method == "PUT" and path == f"{self.pull_path}/merge":
            assert body == {"sha": self.expected_sha, "merge_method": "squash"}
            behavior = self.puts.pop(0)
            if isinstance(behavior, Exception):
                raise behavior
            if behavior == "merge":
                self.land()
                return GitHubResponse(200, {"merged": True, "sha": self.merge_sha})
            if callable(behavior):
                return behavior(self)
            return behavior
        raise AssertionError(f"unexpected GitHub call {method} {path}")

    def land(self) -> None:
        """GitHub finishes the merge of the current head."""

        self.pull = {
            **self.pull,
            "state": "closed",
            "merged": True,
            "mergeable": None,
            "merge_commit_sha": self.merge_sha,
        }

    @property
    def put_count(self) -> int:
        return sum(1 for method, _path in self.calls if method == "PUT")

    @property
    def get_count(self) -> int:
        return sum(1 for method, _path in self.calls if method == "GET")


def build_service(
    database: Database,
    transport: PullStateTransport,
    clock: Clock,
    *,
    acceptance: Any,
    events: EventStore | None = None,
) -> tuple[ReviewService, MergeEffectJournal]:
    """The production ``ReviewService`` over the REAL ``GitHubClient``."""

    own = database is acceptance.database
    events = events or EventStore(database)
    journal = MergeEffectJournal(database, now=clock.now, lease_seconds=300)
    client = GitHubClient(transport=transport, journal=journal)
    service = ReviewService(
        database=database,
        events=events,
        projects=PROJECTS,
        queue=QueueService(database, events, {"demo"}, now=lambda: NOW),
        github=client,
        merge=IntegrationMerge(projects=PROJECTS, github=client, git=acceptance.git),
        # A second connection gets its OWN database-bound collaborators
        # (sqlite connections are thread-bound); only the stateless
        # recording fakes are shared.
        window=(
            acceptance.window
            if own
            else CiWindow(
                database=database,
                status=acceptance.ci,
                max_unresolved=2,
                now=lambda: NOW,
            )
        ),
        linear=acceptance.linear,
        qa=acceptance.qa if own else QaRouter(database=database, events=events),
        lead=acceptance.claude,
        settlements=MergeSettlements(database, events, now=lambda: NOW),
        merge_journal=journal,
        acceptance=(
            acceptance.gates
            if own
            else AcceptanceGates(database, events=events, now=lambda: NOW)
        ),
        assignments=(
            acceptance.assignments
            if own
            else LeadAssignments(database, events=events, now=lambda: NOW)
        ),
        now=clock.now,
    )
    return service, journal


@dataclass
class Harness:
    configured: tuple[Path, Path]
    acceptance: Any
    transport: PullStateTransport
    clock: Clock
    service: ReviewService
    journal: MergeEffectJournal
    monkeypatch: pytest.MonkeyPatch

    @property
    def database(self) -> Database:
        return self.acceptance.database

    def flow(self) -> Any:
        from hermes_orchestrator.merger_turns import (
            PARK_NOT_OFFERABLE,
            ParkReoffer,
        )

        return types.SimpleNamespace(
            reviews=self.service,
            manifest_root=self.acceptance.root,
            database=self.database,
            # INFRA-497: this harness has no seat transport, so a
            # replaced-Reviewer park is what the Codex transport reports.
            turns=types.SimpleNamespace(
                reoffer_refused_merge_park=lambda _project, _review: ParkReoffer(
                    PARK_NOT_OFFERABLE
                )
            ),
        )

    def cli(self, *arguments: str) -> tuple[int, Any]:
        import hermes_orchestrator.cli as cli_module

        self.monkeypatch.setattr(
            cli_module, "_open_merge_flow", lambda settings, runtime: self.flow()
        )
        result = invoke([*base_arguments(self.configured), *arguments, "--json"])
        return result.exit_code, json.loads(result.stdout)

    def resolve(self, **overrides: Any) -> tuple[int, Any]:
        fields = {"project": "demo", "issue": ISSUE, "event": EVENT, "pr": str(PR)}
        fields.update(overrides)
        return self.cli(
            "merge-reconcile",
            "--resolve",
            *(part for key, value in fields.items() for part in (f"--{key}", value)),
        )

    def settle(self, *, wait_seconds: float = 0.0) -> tuple[int, Any]:
        return self.cli(
            "merge-settle", "--project", "demo", "--review", REVIEW,
            "--wait-seconds", str(wait_seconds),
        )  # fmt: skip

    def settle_with_the_default_wait(self) -> tuple[int, Any]:
        """``merge-settle`` exactly as an agent runs it: no
        ``--wait-seconds`` at all."""

        return self.cli("merge-settle", "--project", "demo", "--review", REVIEW)

    def effect_or_none(self) -> dict[str, Any] | None:
        row = self.database.execute(
            "SELECT * FROM github_merge_effects WHERE effect_id = ?", (EFFECT,)
        ).fetchone()
        return None if row is None else dict(row)

    def ledger_rows(self) -> list[tuple[str, str]]:
        return [
            (str(row["merge_sha"]), str(row["candidate_sha"]))
            for row in self.database.execute(
                "SELECT merge_sha, candidate_sha FROM ci_merge_ledger"
            ).fetchall()
        ]

    def bump_reviewer_generation(self) -> None:
        """The Reviewer was replaced: the ready channel's generation is no
        longer the one the settlement was recorded under."""

        with self.database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE reviewer_channels SET generation = generation + 1 "
                "WHERE project_key = 'demo' AND state = 'ready'"
            )
        assert cursor.rowcount == 1

    def effect_row(self) -> dict[str, Any]:
        row = self.database.execute(
            "SELECT * FROM github_merge_effects WHERE effect_id = ?", (EFFECT,)
        ).fetchone()
        assert row is not None
        return dict(row)

    def review_state(self) -> str:
        return str(
            self.database.scalar(
                "SELECT state FROM reviews WHERE review_id = ?", (REVIEW,)
            )
        )

    def settlement_state(self) -> str:
        return str(
            self.database.scalar(
                "SELECT state FROM merge_settlements WHERE settlement_id = ?",
                (REVIEW,),
            )
        )

    def wake_state(self) -> str:
        return str(
            self.database.scalar(
                "SELECT state FROM wake_deliveries WHERE project_key = 'demo' "
                "AND event_id = ?",
                (EVENT,),
            )
        )

    def resolved_events(self) -> list[dict[str, Any]]:
        return [
            json.loads(row["payload_json"])
            for row in self.database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'merge_effect.resolved' AND aggregate_id = ? ORDER BY rowid",
                (EFFECT,),
            ).fetchall()
        ]

    def snapshot(self) -> dict[str, Any]:
        """Whole rows of every table the operation may touch plus the
        event journal's total -- the zero-write oracle."""

        rows: dict[str, Any] = {
            table: [
                tuple(row)
                for row in self.database.execute(
                    f"SELECT * FROM {table} ORDER BY rowid"
                ).fetchall()
            ]
            for table in SNAPSHOT_TABLES
        }
        rows["events"] = int(self.database.scalar("SELECT COUNT(*) FROM events"))
        return rows


@pytest.fixture
def harness(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> Iterator[Harness]:
    # The harness and the CLI runtime open the SAME state.db on separate
    # connections, exactly as an operator command beside the daemon does.
    state_dir = configured_repo[1]
    state_dir.mkdir(parents=True, exist_ok=True)
    acceptance = Acceptance(state_dir)
    transport = PullStateTransport()
    clock = Clock(NOW)
    service, journal = build_service(
        acceptance.database,
        transport,
        clock,
        acceptance=acceptance,
        events=acceptance.events,
    )
    try:
        yield Harness(
            configured_repo, acceptance, transport, clock, service, journal, monkeypatch
        )
    finally:
        acceptance.close()


def stage_unknown_outcome(
    harness: Harness,
    *,
    parked: bool = True,
    elapsed: float = 3600.0,
    first_put: Any = None,
) -> None:
    """The 2026-09-20 incident: approved, and the merge call died in
    transport. The current runtime leaves a typed WAIT (effect
    ``attempted`` under its lease, settlement back to ``recorded``, review
    ``approved``). With ``parked`` the rows are then put in the shape an
    OLDER runtime left behind and that may still exist in a live state:
    review ``reconciliation_required``, settlement ``failed``. The
    attempt's lease has expired (an hour later)."""

    acceptance = harness.acceptance
    event, branch, number = acceptance.prepare(ISSUE, REVIEWED, pr_number=PR)
    assert (event.event_id, branch, number) == (EVENT, BRANCH, PR)

    async def run() -> None:
        admitted = acceptance.admission.admit("demo", event, received_generation=1)
        record = await harness.service.record_verdict(
            admitted, ISSUE, verdict_for(branch, number, sha=REVIEWED)
        )
        assert record.review_id == REVIEW
        harness.transport.puts.append(
            RuntimeError("connection reset") if first_put is None else first_put
        )
        outcome = await harness.service.merge_approved(REVIEW)
        assert outcome.state == "deferred"
        assert outcome.reason.startswith("merge_outcome_pending: ")
        assert outcome.retry_after == harness.effect_row()["claim_expires_at"]
        assert harness.effect_row()["state"] == "attempted"
        assert (harness.review_state(), harness.settlement_state()) == (
            "approved",
            "recorded",
        )
        if parked:
            settlements = harness.service._settlements
            token = settlements.claim(REVIEW)
            assert token is not None
            settlements.mark_failed(REVIEW, token=token, reason="legacy park")
            harness.service._transition(
                harness.service._get(REVIEW),
                "reconciliation_required",
                reason="merge ownership is ambiguous (legacy runtime)",
            )

    asyncio.run(run())
    harness.clock.advance(elapsed)
    effect = harness.effect_row()
    assert effect["state"] == "attempted" and effect["claim_token"] is not None
    assert harness.transport.put_count == 1
    assert harness.wake_state() == "admitted"
    if parked:
        assert harness.review_state() == "reconciliation_required"
        assert harness.settlement_state() == "failed"


# -- (a) merged at the effect's head ----------------------------------------


def test_merged_at_the_effect_head_completes_effect_and_settles(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness)
    harness.transport.land()
    before = harness.effect_row()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert (payload["state"], payload["merge_sha"]) == ("merged", MERGE)
    assert payload["observed"] == {
        "repository": REPOSITORY,
        "number": PR,
        "state": "closed",
        "merged": True,
        "head_sha": REVIEWED,
        "head_ref": BRANCH,
        "base_ref": "main",
        "merge_commit_sha": MERGE,
    }
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"]) == {
        "merged": True,
        "observed": True,
        "sha": MERGE,
    }
    assert (effect["claim_token"], effect["claim_expires_at"]) == (None, None)
    # The immutable binding of the ONE effect row is untouched.
    for column in (
        "effect_id",
        "repository",
        "pr_number",
        "head_sha",
        "head_ref",
        "base_ref",
        "merge_method",
        "request_json",
        "created_at",
    ):
        assert effect[column] == before[column]
    assert (
        int(harness.database.scalar("SELECT COUNT(*) FROM github_merge_effects")) == 1
    )
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    # Settled as a normal merge: the CI ledger carries the observed sha.
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    [event] = harness.resolved_events()
    assert event["resolution"] == "merged"
    assert (event["from_state"], event["to_state"]) == ("attempted", "completed")
    assert event["review_reopened"] is True
    assert event["observed"] == payload["observed"]
    assert event["effect_head_sha"] == REVIEWED and event["pr_number"] == PR
    # Never a merge call: only the original failed PUT ever happened.
    assert harness.transport.put_count == 1

    settled = harness.snapshot()
    replay_code, replay = harness.resolve()
    assert replay_code == 0
    assert (replay["resolution"], replay["state"], replay["merge_sha"]) == (
        "merged",
        "merged",
        MERGE,
    )
    assert harness.snapshot() == settled
    assert harness.transport.put_count == 1


def test_an_explicit_identity_chain_is_accepted_and_not_used(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness)
    harness.transport.land()
    code, payload = harness.cli(
        "merge-reconcile", "--resolve", "--project", "demo", "--issue", ISSUE,
        "--event", EVENT, "--pr", str(PR), "--merge-sha", "f" * 40,
    )  # fmt: skip
    assert code == 0, payload
    assert (payload["resolution"], payload["merge_sha"]) == ("merged", MERGE)
    assert harness.transport.put_count == 1


def test_crash_between_effect_cas_and_settle_converges_on_rerun(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness)
    harness.transport.land()
    original = harness.service.merge_approved

    async def crash(review_id: str) -> Any:
        raise RuntimeError("process killed after the effect compare-and-set")

    harness.monkeypatch.setattr(harness.service, "merge_approved", crash)
    code, payload = harness.resolve()
    assert code == 1 and "process killed" in payload["error"]
    assert harness.effect_row()["state"] == "completed"
    # The reopen committed WITH the effect: nothing is left parked.
    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"

    harness.monkeypatch.setattr(harness.service, "merge_approved", original)
    code, payload = harness.resolve()

    assert code == 0, payload
    assert (payload["resolution"], payload["merge_sha"]) == ("merged", MERGE)
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert len(harness.resolved_events()) == 1
    assert (
        int(harness.database.scalar("SELECT COUNT(*) FROM github_merge_effects")) == 1
    )
    assert harness.transport.put_count == 1


# -- (a2) F1: an effect bound to a head that is not the reviewed sha --------


def bind_the_effect_to_a_combined_head(harness: Harness) -> None:
    """Put the rows in the aggregate/repair-FOUNDER shape.

    ``_drive_merge`` binds a founding review's merge effect to the
    tracked COMBINED head of its aggregate pull request, never to the
    review's own immutable ``reviewed_sha`` -- stacked aggregate pull
    requests are the normal operating model. The durable consequence is
    exactly this: one effect row whose bound head is not the review's
    ``reviewed_sha``, and a pull request whose live head is that bound
    head. Everything the convergence step compares is read from those
    two, so staging them directly is the whole founder case; the
    aggregate designation itself is proven in
    ``tests/test_stacked_candidates.py``.
    """

    request = json.loads(harness.effect_row()["request_json"])
    request["sha"] = COMBINED
    with harness.database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE github_merge_effects SET head_sha = ?, request_json = ? "
            "WHERE effect_id = ?",
            (COMBINED, json.dumps(request), EFFECT),
        )
    assert cursor.rowcount == 1
    harness.transport.pull = payload_for(
        head={"sha": COMBINED, "ref": BRANCH, "repo": {"full_name": REPOSITORY}}
    )
    harness.transport.expected_sha = COMBINED
    harness.transport.merge_sha = COMBINED_MERGE
    git = harness.acceptance.git
    git.ancestor[(COMBINED_MERGE, "origin/main")] = True
    git.ancestor[(COMBINED, COMBINED_MERGE)] = False
    git.trees[COMBINED_MERGE] = "tree-" + COMBINED
    git.trees[COMBINED] = "tree-" + COMBINED


def test_a_founder_effect_merged_at_its_combined_head_settles(
    harness: Harness,
) -> None:
    """F1: the head compared with GitHub is the EFFECT row's own bound
    head. Before the fix this refused ``resolve_effect_head_not_reviewed_
    head`` with zero writes and no supported command behind it."""

    stage_unknown_outcome(harness)
    bind_the_effect_to_a_combined_head(harness)
    harness.transport.land()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert payload["observed"]["head_sha"] == COMBINED
    assert (payload["state"], payload["merge_sha"]) == ("merged", COMBINED_MERGE)
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"]) == {
        "merged": True,
        "observed": True,
        "sha": COMBINED_MERGE,
    }
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(COMBINED_MERGE, COMBINED)]
    [event] = harness.resolved_events()
    assert event["effect_head_sha"] == COMBINED
    assert event["reviewed_sha"] == REVIEWED
    assert harness.transport.put_count == 1


def test_a_founder_effect_open_at_its_combined_head_reopens_the_review(
    harness: Harness,
) -> None:
    """The other direction of F1: open and unmerged at the effect's own
    bound head resets exactly like an ordinary review's."""

    stage_unknown_outcome(harness)
    bind_the_effect_to_a_combined_head(harness)
    before = harness.effect_row()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "retry_safe"
    assert payload["observed"]["head_sha"] == COMBINED
    assert payload["observed"]["merged"] is False
    # Reclaimable, and still bound to the head the attempt carried.
    assert harness.effect_row() == before
    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"
    [event] = harness.resolved_events()
    assert event["resolution"] == "retry_safe"
    assert event["effect_head_sha"] == COMBINED
    assert harness.transport.put_count == 1



# -- (b) open and unmerged at the effect's head -----------------------------


def test_open_unmerged_reopens_the_review_and_merge_settle_merges(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness)
    before = harness.effect_row()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "retry_safe"
    assert payload["state"] is None and payload["merge_sha"] is None
    assert payload["observed"]["state"] == "open"
    assert payload["observed"]["merged"] is False
    # The expired row itself is untouched: the merge call reclaims it.
    assert harness.effect_row() == before
    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"
    [event] = harness.resolved_events()
    assert event["resolution"] == "retry_safe"
    assert (event["from_state"], event["to_state"]) == ("attempted", "attempted")
    assert event["review_reopened"] is True
    assert harness.transport.put_count == 1

    # Replay: nothing is parked any more -> the same answer, zero writes.
    reset = harness.snapshot()
    code, payload = harness.resolve()
    assert code == 0 and payload["resolution"] == "retry_safe"
    assert harness.snapshot() == reset

    # F2: the Reviewer was replaced meanwhile. The approval is sha-exact
    # and the merge is head-guarded, so the retry still merges.
    harness.bump_reviewer_generation()
    harness.transport.puts.append("merge")
    code, payload = harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert harness.transport.put_count == 2
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"]) == {"merged": True, "sha": MERGE}
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert (
        int(harness.database.scalar("SELECT COUNT(*) FROM github_merge_effects")) == 1
    )


def test_merge_settle_itself_clears_a_legacy_park_and_retries(
    harness: Harness,
) -> None:
    """INFRA-403 (C1): ``merge-settle`` no longer dead-ends on the shape
    an OLDER runtime left behind (review ``reconciliation_required``,
    settlement ``failed``). Its own convergence runs before both returns,
    so one pass reopens the review and retries the head-guarded merge --
    ``--resolve`` is a backup, not the only way out."""

    stage_unknown_outcome(harness)
    harness.transport.puts.append("merge")

    code, payload = harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert harness.transport.put_count == 2  # the failed PUT + ONE retry
    assert harness.effect_row()["state"] == "completed"
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]


def park_on_a_failed_post_merge_proof(harness: Harness) -> None:
    """The CURRENT runtime's own ``reconciliation_required``: the merge
    LANDED and was recorded on the effect row, and the post-merge proof
    (``prove_landed``) then failed, so the review is parked and the issue
    is HELD -- ``record_verdict`` refuses a next verdict while it exists."""

    harness.transport.land()
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE github_merge_effects SET state = 'completed', "
            "response_json = ?, claim_token = NULL, claim_expires_at = NULL",
            (json.dumps({"merged": True, "sha": MERGE}),),
        )
    settlements = harness.service._settlements
    token = settlements.claim(REVIEW)
    assert token is not None
    settlements.mark_failed(REVIEW, token=token, reason=POST_MERGE_PROOF_FAILED)
    harness.service._transition(
        harness.service._get(REVIEW),
        "reconciliation_required",
        reason=POST_MERGE_PROOF_FAILED,
    )
    assert (harness.review_state(), harness.settlement_state()) == (
        "reconciliation_required",
        "failed",
    )


#: What ``IntegrationMerge.prove_landed`` raises when the merge commit
#: cannot be proven to carry the reviewed candidate.
POST_MERGE_PROOF_FAILED = "merge commit is not reachable from the integration branch"


def test_merge_settle_leaves_a_post_merge_proof_park_alone(harness: Harness) -> None:
    """INFRA-403 (I1, third critique): ``reconciliation_required`` is not
    only a legacy shape. The current runtime parks a review there when
    the post-merge proof fails, and that park deliberately HOLDS the
    issue. An ordinary ``merge-settle`` must not silently clear an
    operator hold -- it names the command that does."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    park_on_a_failed_post_merge_proof(harness)
    before = harness.snapshot()

    code, payload = harness.settle()

    assert code == 1
    assert harness.review_state() == "reconciliation_required"
    assert harness.settlement_state() == "failed"
    assert POST_MERGE_PROOF_FAILED in payload[0]["reason"]
    assert "merge-reconcile --resolve" in payload[0]["reason"]
    assert harness.snapshot() == before  # zero writes
    assert harness.transport.put_count == 1


def test_resolve_is_the_way_out_of_a_post_merge_proof_park(harness: Harness) -> None:
    """The named command still clears it, so the hold is not a dead end."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    park_on_a_failed_post_merge_proof(harness)

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.transport.put_count == 1


def test_live_attempt_lease_is_a_wait_with_retry_after(harness: Harness) -> None:
    """While the attempt's lease is live its merge call may still be in
    flight (or GitHub still finishing it), so "open" proves nothing."""

    stage_unknown_outcome(harness)
    harness.clock.advance(-3600 + 10)
    before = harness.snapshot()

    code, payload = harness.resolve()

    assert code == 1
    assert payload["code"] == "resolve_attempt_lease_live"
    assert payload["retry_after"] == harness.effect_row()["claim_expires_at"]
    assert payload["observed"]["state"] == "open"
    assert harness.snapshot() == before
    assert harness.transport.put_count == 1

    # What clears it: time. After ``retry_after`` the same command answers.
    harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS)
    code, payload = harness.resolve()
    assert code == 0 and payload["resolution"] == "retry_safe"


def test_merged_without_a_merge_commit_yet_is_a_short_wait(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness)
    harness.transport.pull = merged_payload(merge_commit_sha=None)
    before = harness.snapshot()

    code, payload = harness.resolve()

    assert code == 1 and payload["code"] == "resolve_attempt_lease_live"
    assert payload["retry_after"] is not None
    assert harness.snapshot() == before
    harness.transport.land()
    code, payload = harness.resolve()
    assert code == 0 and payload["resolution"] == "merged"
    assert harness.transport.put_count == 1


# -- (c) GitHub proves the attempt did NOT land and cannot be retried -------

MOVED = {"sha": MOVED_HEAD, "ref": BRANCH, "repo": {"full_name": REPOSITORY}}


@pytest.mark.parametrize(
    "pull",
    [
        pytest.param(payload_for(state="closed"), id="closed-unmerged"),
        pytest.param(payload_for(head=MOVED), id="head-changed"),
        pytest.param(merged_payload(head=MOVED), id="merged-at-different-head"),
        pytest.param(
            payload_for(base={"ref": "release", "repo": {"full_name": REPOSITORY}}),
            id="base-not-integration-branch",
        ),
    ],
)
def test_an_attempt_that_cannot_have_landed_reopens_and_ends_stale(
    harness: Harness, pull: dict[str, Any]
) -> None:
    """F4: each of these readings proves the merge call (which carried the
    exact head) did not land. No refusal, no dead end: the review reopens,
    the dead effect row is deleted, and ordinary ``merge-settle``
    classification ends the review ``stale`` and releases the Reviewer."""

    stage_unknown_outcome(harness)
    harness.transport.pull = pull

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "retry_safe"
    assert payload["effect_state"] is None
    assert harness.effect_or_none() is None
    assert harness.review_state() == "approved"
    assert harness.settlement_state() == "recorded"
    [event] = harness.resolved_events()
    assert (event["from_state"], event["to_state"]) == ("attempted", "discarded")
    assert event["observed"] == payload["observed"]

    code, payload = harness.settle()

    assert payload[0]["state"] == "stale"
    assert harness.review_state() == "stale"
    assert harness.settlement_state() == "failed"
    # The Reviewer is released, and a new verdict for the issue is free to
    # be recorded (``stale`` is superseded like any ended review).
    assert harness.wake_state() == "completed"
    assert harness.transport.put_count == 1


# -- (d) the short refusal table: zero writes -------------------------------


@pytest.mark.parametrize(
    "response",
    [
        pytest.param(GitHubResponse(404, {"message": "Not Found"}), id="404"),
        pytest.param(GitHubResponse(502, {"message": "Bad Gateway"}), id="5xx"),
        pytest.param(RuntimeError("connection reset"), id="transport-failure"),
        pytest.param(
            GitHubResponse(200, {"number": PR, "state": "open"}),
            id="malformed-payload",
        ),
    ],
)
def test_an_unreadable_github_refuses_with_zero_writes_and_a_rerun_clears_it(
    harness: Harness, response: Any
) -> None:
    stage_unknown_outcome(harness)
    harness.transport.gets.append(response)
    before = harness.snapshot()

    exit_code, payload = harness.resolve()

    assert exit_code == 1
    assert payload["code"] == "resolve_github_read_failed"
    assert payload["observed"] == {}
    assert harness.snapshot() == before
    # What clears it: run it again once GitHub answers.
    exit_code, payload = harness.resolve()
    assert exit_code == 0 and payload["resolution"] == "retry_safe"
    assert harness.transport.put_count == 1


@pytest.mark.parametrize(
    ("overrides", "needle"),
    [
        pytest.param({"pr": "4032"}, "resolve_identity_mismatch", id="other-pr"),
        pytest.param({"issue": "ENG-999"}, "not part of the emitted", id="other-issue"),
        pytest.param({"project": "nope"}, "unknown project", id="other-project"),
    ],
)
def test_bad_arguments_refuse_before_any_github_read(
    harness: Harness, overrides: dict[str, str], needle: str
) -> None:
    stage_unknown_outcome(harness)
    before = harness.snapshot()
    reads = harness.transport.get_count

    code, payload = harness.resolve(**overrides)

    assert code == 1 and needle in payload["error"]
    assert harness.snapshot() == before
    assert harness.transport.get_count == reads


def test_review_without_a_merge_effect_has_nothing_to_resolve(
    harness: Harness,
) -> None:
    acceptance = harness.acceptance
    event, branch, number = acceptance.prepare(ISSUE, REVIEWED, pr_number=PR)

    async def approve() -> None:
        admitted = acceptance.admission.admit("demo", event, received_generation=1)
        await harness.service.record_verdict(
            admitted, ISSUE, verdict_for(branch, number, sha=REVIEWED)
        )

    asyncio.run(approve())
    before = harness.snapshot()
    reads = harness.transport.get_count

    code, payload = harness.resolve()

    assert code == 0 and payload["resolution"] == "nothing_to_resolve"
    assert harness.snapshot() == before
    assert harness.transport.get_count == reads
    assert harness.transport.put_count == 0


# -- competing mutations -----------------------------------------------------


def in_second_connection(
    harness: Harness, action: Callable[[ReviewService], Any]
) -> Callable[[], None]:
    """A GET hook that runs ``action`` to completion on a SECOND database
    connection (its own thread, its own ``ReviewService`` and journal)
    between this resolver's GitHub read and its compare-and-set."""

    def hook() -> None:
        failures: list[BaseException] = []

        def run() -> None:
            database = Database.open(harness.configured[1] / "state.db")
            try:
                service, _journal = build_service(
                    database,
                    harness.transport,
                    harness.clock,
                    acceptance=harness.acceptance,
                )
                asyncio.run(action(service))
            except BaseException as error:  # surfaced to the test below
                failures.append(error)
            finally:
                database.close()

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        assert failures == []

    return hook


def manifest_of(harness: Harness) -> Any:
    from hermes_orchestrator.manifests import read_manifest_snapshot

    root = harness.acceptance.root
    return read_manifest_snapshot(root / f"{EVENT}.json", root=root).manifest


def test_two_resolvers_race_exactly_one_compare_and_set_wins(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness)
    harness.transport.land()
    manifest = manifest_of(harness)
    winners: list[Any] = []

    async def competitor(service: ReviewService) -> None:
        winners.append(
            await service.resolve_unknown_merge(
                project_key="demo", issue_id=ISSUE, manifest=manifest, pr_number=PR
            )
        )

    harness.transport.after_get = in_second_connection(harness, competitor)

    code, payload = harness.resolve()

    assert [winner.kind for winner in winners] == ["merged"]
    assert code == 1
    assert payload["code"] == "resolve_effect_changed_concurrently"
    assert harness.effect_row()["state"] == "completed"
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert len(harness.resolved_events()) == 1
    # What clears it: the loser re-reads on its next run and replays.
    after = harness.snapshot()
    code, payload = harness.resolve()
    assert code == 0 and payload["resolution"] == "merged"
    assert harness.snapshot() == after
    assert harness.transport.put_count == 1


def test_a_stale_open_read_never_disturbs_a_merge_that_completed_meanwhile(
    harness: Harness,
) -> None:
    """Between this resolver's "open" read and its writes, another
    connection reopens AND merge-settles to completion. The stale read
    writes nothing and no third merge call happens."""

    stage_unknown_outcome(harness)
    manifest = manifest_of(harness)

    async def resolve_then_settle(service: ReviewService) -> None:
        await service.resolve_unknown_merge(
            project_key="demo", issue_id=ISSUE, manifest=manifest, pr_number=PR
        )
        harness.transport.puts.append("merge")
        outcome = await service.merge_approved(REVIEW)
        assert outcome.state == "merged"

    harness.transport.gets.append(payload_for())
    harness.transport.after_get = in_second_connection(harness, resolve_then_settle)

    code, _payload = harness.resolve()

    assert code == 0
    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"]) == {"merged": True, "sha": MERGE}
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.transport.put_count == 2  # the failed PUT + ONE real merge
    assert len(harness.resolved_events()) == 1


def test_a_stale_closed_read_cannot_delete_a_row_another_writer_took(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness)
    manifest = manifest_of(harness)

    async def reclaim(service: ReviewService) -> None:
        await service.resolve_unknown_merge(
            project_key="demo", issue_id=ISSUE, manifest=manifest, pr_number=PR
        )
        harness.transport.puts.append("merge")
        assert (await service.merge_approved(REVIEW)).state == "merged"

    harness.transport.gets.append(payload_for(state="closed"))
    harness.transport.after_get = in_second_connection(harness, reclaim)

    code, payload = harness.resolve()

    assert code == 1
    assert payload["code"] == "resolve_effect_changed_concurrently"
    assert harness.effect_row()["state"] == "completed"
    assert harness.review_state() == "merged"
    assert harness.transport.put_count == 2


# -- (f) a merge that lands after the review was superseded (INFRA-403 C1) ---

#: The NEWER candidate for the same issue: recording its verdict is what
#: supersedes the approved review whose merge is still in flight.
SECOND = "d403".ljust(40, "4")
SECOND_PR = PR + 1
SECOND_REVIEW = "review:demo:evt-2"


def hold_reviewer(harness: Harness, held: bool) -> None:
    """One candidate occupies the Reviewer at a time (INFRA-221), so the
    first candidate's still-``admitted`` wake has to step aside while the
    newer candidate's wake is registered and delivered -- exactly what
    replacing the Reviewer does in production. The wake is put back
    ``admitted`` afterwards: holding it is the very symptom under test."""

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = ? WHERE project_key = 'demo' "
            "AND event_id = ?",
            ("admitted" if held else "pending", EVENT),
        )


def supersede_with_a_newer_candidate(harness: Harness) -> None:
    """Exactly what production does when the Reviewer approves a fresh
    candidate for the same issue while the first one's merge is still in
    flight: the REAL ``record_verdict`` supersedes every other approved
    review of the issue."""

    acceptance = harness.acceptance
    hold_reviewer(harness, False)
    event, branch, number = acceptance.prepare(ISSUE, SECOND, pr_number=SECOND_PR)

    async def run() -> None:
        admitted = acceptance.admission.admit("demo", event, received_generation=1)
        record = await harness.service.record_verdict(
            admitted, ISSUE, verdict_for(branch, number, sha=SECOND)
        )
        assert record.review_id == SECOND_REVIEW

    asyncio.run(run())
    hold_reviewer(harness, True)
    assert harness.review_state() == "superseded"
    assert harness.wake_state() == "admitted"


def assert_converged_on_the_landed_merge(harness: Harness) -> None:
    """The merge is a fact on GitHub, so the review bound to it carries
    the whole receipt -- and no second merge call ever happened."""

    effect = harness.effect_row()
    assert effect["state"] == "completed"
    assert json.loads(effect["response_json"]) == {
        "merged": True,
        "observed": True,
        "sha": MERGE,
    }
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    [resolved] = harness.resolved_events()
    assert resolved["resolution"] == "merged"
    assert (resolved["from_state"], resolved["to_state"]) == ("attempted", "completed")
    assert resolved["review_reopened"] is True
    assert harness.transport.put_count == 1
    # The newer candidate is untouched: its own review is still approved
    # and is reviewed/merged on top of the new main as usual.
    assert (
        harness.database.scalar(
            "SELECT state FROM reviews WHERE review_id = ?", (SECOND_REVIEW,)
        )
        == "approved"
    )


def test_a_superseded_review_converges_its_landed_merge_on_the_daemon_tick(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    harness.transport.land()  # GitHub finished the slow merge
    harness.clock.advance(10_000)

    outcomes = asyncio.run(harness.service.resume_pending_merges("demo"))

    assert [outcome.state for outcome in outcomes] == ["merged"]
    assert_converged_on_the_landed_merge(harness)
    # Replay: the pass is a no-op once the settlement is settled.
    settled = harness.snapshot()
    assert asyncio.run(harness.service.resume_pending_merges("demo")) == ()
    assert harness.snapshot() == settled


def test_a_superseded_review_converges_its_landed_merge_through_merge_settle(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    harness.transport.land()
    harness.clock.advance(10_000)

    code, payload = harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert_converged_on_the_landed_merge(harness)
    settled = harness.snapshot()
    code, payload = harness.settle()
    assert code == 0 and payload[0]["state"] == "merged"
    assert harness.snapshot() == settled


def test_a_superseded_review_converges_its_landed_merge_through_resolve(
    harness: Harness,
) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    harness.transport.land()
    harness.clock.advance(10_000)

    code, payload = harness.resolve()

    assert code == 0, payload
    assert (payload["resolution"], payload["state"]) == ("merged", "merged")
    assert_converged_on_the_landed_merge(harness)


def test_a_superseded_review_with_an_ALREADY_completed_effect_converges(
    harness: Harness,
) -> None:
    """The crash window between the effect's completion and the review's
    own ``merged`` transition: the merge is already recorded on the
    effect row when the fresh verdict supersedes the review. Both the
    settle path and ``--resolve`` still record it."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    harness.transport.land()
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE github_merge_effects SET state = 'completed', "
            "response_json = ?, claim_token = NULL, claim_expires_at = NULL",
            (json.dumps({"merged": True, "sha": MERGE}),),
        )
    supersede_with_a_newer_candidate(harness)

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert harness.transport.put_count == 1


def test_a_superseded_review_whose_merge_did_not_land_stays_superseded(
    harness: Harness,
) -> None:
    """The other half of the same fact: no merge, nothing to record. The
    unlanded attempt is discarded, the review keeps the state the fresh
    verdict gave it, and its wake is released."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    harness.transport.pull = payload_for(state="closed")
    harness.clock.advance(10_000)

    outcomes = asyncio.run(harness.service.resume_pending_merges("demo"))

    assert [outcome.state for outcome in outcomes] == ["superseded"]
    assert harness.effect_or_none() is None
    assert harness.review_state() == "superseded"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == []
    assert harness.transport.put_count == 1


def assert_the_unlanded_attempt_was_discarded_once(harness: Harness) -> None:
    """Nothing merged, so nothing outlives the attempt: the row is gone,
    the review keeps the state the fresh verdict gave it, its wake is
    released and exactly one event records the resolution."""

    assert harness.effect_or_none() is None
    assert harness.review_state() == "superseded"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == []
    [resolved] = harness.resolved_events()
    assert resolved["resolution"] == "retry_safe"
    assert (resolved["from_state"], resolved["to_state"]) == ("attempted", "discarded")
    assert harness.transport.put_count == 1
    # The newer candidate is untouched: its own review carries the work.
    assert (
        harness.database.scalar(
            "SELECT state FROM reviews WHERE review_id = ?", (SECOND_REVIEW,)
        )
        == "approved"
    )


def test_a_superseded_review_whose_merge_did_not_land_ends_while_still_open(
    harness: Harness,
) -> None:
    """INFRA-403 (C1, third critique): the OTHER unlanded shape. The pull
    request is still OPEN at the bound head, which used to read as
    "retriable" -- but the review is superseded, so ``_drive_merge``
    returns at the approved gate and no retry can ever happen. The row
    stayed ``attempted``, so every daemon tick read GitHub again, forever,
    with the Reviewer's wake held ``admitted``. One tick ends it."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    harness.clock.advance(10_000)  # the attempt's lease expired

    outcomes = asyncio.run(harness.service.resume_pending_merges("demo"))

    assert [outcome.state for outcome in outcomes] == ["superseded"]
    assert_the_unlanded_attempt_was_discarded_once(harness)
    # The second tick selects nothing: no GitHub read, no write at all.
    settled = harness.snapshot()
    reads = harness.transport.get_count
    assert asyncio.run(harness.service.resume_pending_merges("demo")) == ()
    assert harness.transport.get_count == reads
    assert harness.snapshot() == settled


def test_a_never_ending_502_wait_is_cleared_by_a_fresh_verdict(
    harness: Harness,
) -> None:
    """Sixth critique: the waits that stay unbounded by design (a 5xx, a
    429, a rate-limit 403, an unknown status) are not unclearable. Four
    lease cycles of the same 502 -- the review held ``approved``, the row
    ``attempted``, one merge mutation per lease -- and then the operator's
    ordinary repair, a candidate with a new head, supersedes the review:
    the very next settle pass discards the unlanded row, releases the
    Reviewer and sends no further merge. No new verb, no hand-edited row."""

    stage_unknown_outcome(
        harness,
        parked=False,
        elapsed=0,
        first_put=GitHubResponse(502, {"message": "Bad Gateway"}),
    )
    for _ in range(3):
        harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
        harness.transport.puts.append(GitHubResponse(502, {"message": "Bad Gateway"}))
        outcomes = asyncio.run(harness.service.resume_settlements("demo"))
        assert [outcome.state for outcome in outcomes] == ["deferred"]
    assert harness.review_state() == "approved"
    assert harness.effect_row()["state"] == "attempted"
    assert harness.wake_state() == "admitted"
    assert harness.transport.put_count == 4

    supersede_with_a_newer_candidate(harness)
    harness.clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)

    outcomes = asyncio.run(harness.service.resume_pending_merges("demo"))

    assert [outcome.state for outcome in outcomes] == ["superseded"]
    assert harness.effect_or_none() is None
    assert harness.review_state() == "superseded"
    assert harness.wake_state() == "completed"
    assert harness.transport.put_count == 4


def test_resolve_says_what_it_did_to_a_superseded_reviews_open_attempt(
    harness: Harness,
) -> None:
    """``merge-reconcile --resolve`` used to answer that ``merge-settle``
    "retries the head-guarded merge", which is false for a review a fresh
    verdict superseded. It names the discard and the newer candidate."""

    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    harness.clock.advance(10_000)

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "retry_safe"
    assert "retries the head-guarded merge" not in payload["reason"]
    assert "superseded" in payload["reason"]
    assert payload["effect_state"] is None
    assert_the_unlanded_attempt_was_discarded_once(harness)


# -- the merge lands AFTER the discard (fourth critique, F3) -----------------


def discard_the_open_attempt_of_a_superseded_review(harness: Harness) -> None:
    stage_unknown_outcome(harness, parked=False, elapsed=0)
    supersede_with_a_newer_candidate(harness)
    harness.clock.advance(10_000)
    asyncio.run(harness.service.resume_pending_merges("demo"))
    assert_the_unlanded_attempt_was_discarded_once(harness)


def test_resolve_records_a_merge_that_landed_after_the_discard(
    harness: Harness,
) -> None:
    """INFRA-403 (F3): the discard now also happens while the pull request
    is still OPEN at the bound head -- i.e. while a merge GitHub accepted
    but has not finished can still land. When it does, the effect row is
    already gone, so nothing converges it by itself; ``merge-reconcile
    --resolve`` is its clearing command. No second merge call."""

    discard_the_open_attempt_of_a_superseded_review(harness)
    harness.transport.land()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert payload["observed"]["merged"] is True
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert harness.transport.put_count == 1
    # Replay-safe: the merged review has nothing left to resolve.
    settled = harness.snapshot()
    code, payload = harness.resolve()
    assert code == 0, payload
    assert harness.snapshot() == settled
    assert harness.transport.put_count == 1


def test_resolve_after_the_discard_writes_nothing_when_nothing_merged(
    harness: Harness,
) -> None:
    """The other half: the pull request is still open and unmerged, so
    there is nothing to record -- one read, zero writes."""

    discard_the_open_attempt_of_a_superseded_review(harness)
    before = harness.snapshot()
    reads = harness.transport.get_count

    code, payload = harness.resolve()

    assert code == 0 and payload["resolution"] == "nothing_to_resolve"
    assert harness.snapshot() == before
    assert harness.transport.get_count == reads + 1
    assert harness.transport.put_count == 1


def reviews_on_the_issue(harness: Harness) -> list[tuple[str, str]]:
    return [
        (str(row["review_id"]), str(row["state"]))
        for row in harness.database.execute(
            "SELECT review_id, state FROM reviews WHERE issue_id = ? "
            "ORDER BY rowid",
            (ISSUE,),
        ).fetchall()
    ]


def test_resolve_after_the_discard_converges_under_a_replaced_reviewer(
    harness: Harness,
) -> None:
    """Correction fc050768 (packet 1), the p8 shape: the same F3 path with
    the Reviewer REPLACED while GitHub finished the merge.

    This review owns no effect row, so the crossed-boundary exemption in
    ``_stale_settlement_reason`` cannot apply to it and the
    settlement-claim fence answered ``stale_settlement``. Going through
    ``merge_approved`` therefore wrote first (the superseded review was
    durably re-approved beside the newer candidate's approved review --
    TWO approved reviews on one issue, with a ``review.approved`` event
    for a merge nothing recorded), then refused, then answered
    ``nothing_to_resolve`` on the next run while the pull request was
    merged on GitHub. ``reconcile_external_merge`` is fence-exempt
    because it proves the landing against git and never merges, so the
    landing is recorded once and the issue is never left with two
    approved reviews."""

    discard_the_open_attempt_of_a_superseded_review(harness)
    harness.transport.land()
    harness.bump_reviewer_generation()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert payload["state"] == "merged"
    assert payload["merge_sha"] == MERGE
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert harness.transport.put_count == 1
    # Never two approved reviews: the newer candidate's review is the
    # only approved one on the issue.
    assert reviews_on_the_issue(harness) == [
        (REVIEW, "merged"),
        (SECOND_REVIEW, "approved"),
    ]
    # And no stale_settlement latch behind it: ``merge-settle`` replays
    # the recorded merge instead of refusing forever.
    settled = harness.snapshot()
    code, payload = harness.settle()
    assert code == 0, payload
    assert payload[0]["state"] == "merged"
    assert harness.snapshot() == settled


# -- correction 16bd468e: the proof fails AFTER the reopen -------------------


def event_rows(harness: Harness) -> list[tuple[Any, ...]]:
    """Whole event rows, not a count: the reopen this correction moved
    wrote a ``review.approved`` event beside the two row updates."""

    return [
        tuple(row)
        for row in harness.database.execute(
            "SELECT * FROM events ORDER BY rowid"
        ).fetchall()
    ]


def fail_the_landing_proof(harness: Harness, failing: bool) -> None:
    """The transient half of a post-merge proof failure: the merge commit
    is not (yet) reachable from the integration branch -- a stale fetch,
    or a fetch that failed outright."""

    harness.acceptance.git.ancestor[(MERGE, "origin/main")] = not failing


def test_a_failed_proof_after_the_reopen_writes_nothing_and_resolve_retries(
    harness: Harness,
) -> None:
    """Correction 16bd468e: the p8 shape again, with the landing proof
    failing on the first ``--resolve``.

    The reopen this ENDED review needs used to commit in its own
    transaction BEFORE ``reconcile_external_merge`` ran its git fetch and
    landing proof. A transient failure there therefore left the review
    durably ``approved`` with its settlement back to ``recorded`` and no
    effect row -- a shape ``--resolve`` answered ``nothing to resolve``
    and ``merge-settle`` refused ``stale_settlement``, both forever, even
    once the proof succeeded again. The reopen now happens INSIDE the
    reconciliation's own write transaction, which opens only after the
    proof, so the failed attempt is zero-write by construction and the
    command is simply run again."""

    discard_the_open_attempt_of_a_superseded_review(harness)
    harness.transport.land()
    harness.bump_reviewer_generation()
    fail_the_landing_proof(harness, True)
    before = harness.snapshot()
    before_events = event_rows(harness)
    reviews_before = reviews_on_the_issue(harness)

    code, payload = harness.resolve()

    assert code == 1
    assert payload["error"] == POST_MERGE_PROOF_FAILED
    # Zero writes: whole rows of every table this path touches, and whole
    # event rows -- the reopen's ``review.approved`` is not among them.
    assert harness.snapshot() == before
    assert event_rows(harness) == before_events
    assert (harness.review_state(), harness.settlement_state()) == (
        "superseded",
        "failed",
    )
    assert harness.effect_or_none() is None
    assert reviews_on_the_issue(harness) == reviews_before
    assert harness.transport.put_count == 1

    # Still failing -> still zero-write, however often it is run.
    code, payload = harness.resolve()
    assert code == 1 and payload["error"] == POST_MERGE_PROOF_FAILED
    assert harness.snapshot() == before
    assert event_rows(harness) == before_events

    # The fetch succeeds: the SAME command completes it, and writes
    # exactly what the happy path writes.
    fail_the_landing_proof(harness, False)

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "merged"
    assert payload["state"] == "merged"
    assert payload["merge_sha"] == MERGE
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.wake_state() == "completed"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert harness.transport.put_count == 1
    assert reviews_on_the_issue(harness) == [
        (REVIEW, "merged"),
        (SECOND_REVIEW, "approved"),
    ]
    # And the successful resolve replays as a no-op, from both entry
    # points -- no ``stale_settlement`` latch behind it.
    settled = harness.snapshot()
    settled_events = event_rows(harness)
    code, payload = harness.resolve()
    assert code == 0, payload
    code, payload = harness.settle()
    assert code == 0, payload
    assert payload[0]["state"] == "merged"
    assert harness.snapshot() == settled
    assert event_rows(harness) == settled_events
    assert harness.transport.put_count == 1


def strand_the_row_as_the_uncorrected_reopen_did(harness: Harness) -> None:
    """Exactly what this path committed before correction 16bd468e: the
    reopen, and then nothing (its reconciliation raised)."""

    record = harness.service._get(REVIEW)
    with harness.database.transaction() as connection:
        assert harness.service._reopen_parked_review_in(
            connection, record, landed=True
        )
    assert (harness.review_state(), harness.settlement_state()) == (
        "approved",
        "recorded",
    )
    assert harness.effect_or_none() is None


def test_a_row_already_stranded_by_the_uncorrected_reopen_is_cleared(
    harness: Harness,
) -> None:
    """The correction no longer leaves this shape on a failed proof, but a
    failure between the reconciliation commit and the effect insert can, and a state a
    pre-correction runtime already left in it still needs a way out.
    ``--resolve`` cannot be it: an ``approved`` review that owns no
    effect row is the ORDINARY pre-merge shape, and answering it with a
    GitHub read would make every approved review's ``--resolve`` read
    GitHub (see
    ``test_review_without_a_merge_effect_has_nothing_to_resolve``).

    The way out is ``merge-reconcile`` with the explicit identity chain
    -- the INFRA-194 recovery path -- named for this shape in
    ``docs/operations/merge-unknown-outcome.md``. It is proven here so
    the runbook's instruction is not folklore."""

    discard_the_open_attempt_of_a_superseded_review(harness)
    harness.transport.land()
    harness.bump_reviewer_generation()
    strand_the_row_as_the_uncorrected_reopen_did(harness)
    stranded = harness.snapshot()

    # Neither of this file's two entry points clears it.
    code, payload = harness.resolve()
    assert code == 0
    assert payload["resolution"] == "nothing_to_resolve"
    assert harness.snapshot() == stranded
    code, payload = harness.settle()
    assert code == 1
    assert "stale_settlement" in json.dumps(payload)
    assert harness.snapshot() == stranded

    # The runbook's command does, once and for all.
    code, payload = harness.cli(
        "merge-reconcile",
        "--project", "demo", "--issue", ISSUE, "--event", EVENT,
        "--pr", str(PR), "--submitted-sha", REVIEWED,
        "--final-integration-sha", REVIEWED, "--merge-sha", MERGE,
    )  # fmt: skip

    assert code == 0, payload
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert harness.ledger_rows() == [(MERGE, REVIEWED)]
    assert harness.transport.put_count == 1
    assert reviews_on_the_issue(harness) == [
        (REVIEW, "merged"),
        (SECOND_REVIEW, "approved"),
    ]


def test_resolve_says_merged_not_settled_when_the_claim_is_held_elsewhere(
    harness: Harness,
) -> None:
    """Correction fc050768 (packet 1), the secondary finding: the kind was
    returned unconditionally, so the JSON said ``"resolution": "merged"``
    beside a ``state`` that was not merged. A merge GitHub proves, whose
    reconciliation did not settle the review, is now
    ``merged_not_settled`` -- and the command exits 1."""

    discard_the_open_attempt_of_a_superseded_review(harness)
    harness.transport.land()
    harness.bump_reviewer_generation()
    # Someone else holds the exclusive merge claim: the reconciliation
    # writes its receipts' prerequisites but cannot settle the review.
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE merge_settlements SET state = 'merging', "
            "owner_token = 'other-writer', lease_expires_at = ? "
            "WHERE settlement_id = ?",
            ("2999-01-01T00:00:00+00:00", REVIEW),
        )

    code, payload = harness.resolve()

    assert code == 1, payload
    assert payload["resolution"] == "merged_not_settled"
    assert payload["state"] != "merged"
    assert harness.review_state() != "merged"
    assert harness.transport.put_count == 1


# -- a REJECTED review that ended superseded (fifth critique, I3) ------------


def rejection_for(branch: str, number: int, sha: str) -> Any:
    import json as _json

    from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict

    return parse_verdict(
        _json.dumps(
            {
                "verdict": "corrections_required",
                "repository": "j-paterson/demo",
                "branch": branch,
                "reviewed_sha": sha,
                "packets": [
                    {
                        "severity": "Critical",
                        "repository": "j-paterson/demo",
                        "branch": branch,
                        "reviewed_sha": sha,
                        "evidence": "the change is wrong",
                        "acceptance_criterion": "the change is right",
                        "required_correction": "make it right",
                        "required_tests": ["test_it_is_right"],
                    }
                ],
            }
        ),
        expected=VerdictBinding(
            repository="j-paterson/demo", branch=branch, reviewed_sha=sha
        ),
    ).with_pr_number(number)


def test_resolve_never_reopens_a_rejected_review_a_human_merged_anyway(
    harness: Harness,
) -> None:
    """INFRA-403 (fifth critique, I3): a review that was REJECTED also ends
    ``superseded`` when a fresh verdict arrives, but it never recorded a
    settlement and no merge of it was ever attempted. If a human merges
    that pull request on GitHub anyway, ``merge-reconcile --resolve`` for
    the old event must not reopen the rejection as ``approved``: nothing
    to resolve, zero writes, and no GitHub read either."""

    acceptance = harness.acceptance
    event, branch, number = acceptance.prepare(ISSUE, REVIEWED, pr_number=PR)

    async def reject() -> None:
        admitted = acceptance.admission.admit("demo", event, received_generation=1)
        await harness.service.record_verdict(
            admitted, ISSUE, rejection_for(branch, number, REVIEWED)
        )

    asyncio.run(reject())
    assert harness.review_state() == "corrections_required"
    supersede_with_a_newer_candidate(harness)
    harness.transport.land()
    before = harness.snapshot()
    reads = harness.transport.get_count

    code, payload = harness.resolve()

    assert code == 0, payload
    assert payload["resolution"] == "nothing_to_resolve"
    assert harness.snapshot() == before
    assert harness.transport.get_count == reads
    assert harness.transport.put_count == 0


# -- INFRA-558: a newer Reviewer hold is not the resolved merge's ------------

NEWER = "d403".ljust(40, "4")


def lease_on_the_issue(harness: Harness, history: str) -> tuple[Any, str]:
    """A real lease for ``ISSUE`` with a real transfer journal.

    ``"reopened"``: the hold at REVIEWED, its return to the Builder (the
    INFRA-558 release of a done issue), then the reopened issue's new
    submission at NEWER. ``"released"``: only the hold at REVIEWED and
    its return, so the lease can be reclaimed. ``"never_held"``: only a
    hold at NEWER, so nothing proves the reviewed candidate's hold ever
    ended."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

    harness.service.ci_policy = lambda _project_key: "none"
    leases = WorktreeLeases(
        harness.database, harness.acceptance.events, now=lambda: NOW
    )
    harness.service.lease_transfer = leases
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=ISSUE,
            repo_path="/repo/demo",
            path="/repo/demo-eng-403",
            branch=BRANCH,
            remote="origin",
        )
    )
    steps = [("builder", "reviewer", NEWER)]
    if history in ("reopened", "released"):
        steps = [
            ("builder", "reviewer", REVIEWED),
            ("reviewer", "builder", REVIEWED),
            *(steps if history == "reopened" else ()),
        ]
    for expected, target, head in steps:
        leases.transfer_writer(
            lease.lease_id,
            expected_writer_role=expected,
            expected_writer_ref=None,
            to_writer_role=target,
            to_writer_ref=None,
            observed_head=head,
            tree_clean=True,
            submitted_candidate_sha=head if target == "reviewer" else None,
            clear_submitted_candidate=target == "builder",
        )
    return leases, lease.lease_id


AFTER_MERGE = f"linear:{ISSUE}:after-merge:{REVIEW}"


def after_merge_projected(harness: Harness) -> bool:
    """Whether the merged review's post-merge projection got past the
    writer return (``_transition_after_merge``) and journaled its Linear
    effect. A writer-return failure fails the projection soft: the review
    still reads ``merged`` but this effect is never journaled."""

    return (
        harness.database.scalar(
            "SELECT COUNT(*) FROM external_effects WHERE effect_id = ?",
            (AFTER_MERGE,),
        )
        == 1
    )


def lease_state(harness: Harness, lease_id: str) -> tuple[Any, ...]:
    row = harness.database.execute(
        "SELECT writer_role, writer_generation, submitted_candidate_sha "
        "FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    return tuple(row)


def test_resolve_leaves_a_reopened_issues_newer_reviewer_hold_alone(
    harness: Harness,
) -> None:
    """INFRA-558 (critic): the issue was done and its writer went back to
    the Builder while the review sat ``reconciliation_required``; the
    issue was then reopened and resubmitted, so the Reviewer holds the
    lease at a NEWER sha. Resolving the old merge must settle that merge
    and leave the newer hold alone. Before the fix the writer return
    raised on that lease, so the post-merge projection failed on every
    pass."""

    stage_unknown_outcome(harness)
    _, lease_id = lease_on_the_issue(harness, "reopened")
    held = lease_state(harness, lease_id)
    assert held[0] == "reviewer" and held[2] == NEWER
    harness.transport.land()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert (payload["resolution"], payload["state"]) == ("merged", "merged")
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert lease_state(harness, lease_id) == held
    assert after_merge_projected(harness)
    settled = harness.snapshot()
    replay_code, replay = harness.resolve()
    assert replay_code == 0 and replay["state"] == "merged"
    assert harness.snapshot() == settled
    assert lease_state(harness, lease_id) == held


def test_resolve_takes_the_release_proof_from_a_reclaimed_older_lease(
    harness: Harness,
) -> None:
    """INFRA-558 part 4 (Merger correction 1b6bfb08): the done-issue
    release returned the writer AND the cleanup pass reclaimed that
    lease; the reopened issue then registered a NEW lease, which the
    Reviewer holds at a NEWER sha. The new lease's own journal never
    held the reviewed candidate, so the proof must come from the
    reclaimed lease of the same project and issue. Resolve projects the
    merge, leaves the new hold alone, and a replay writes nothing."""

    from hermes_orchestrator.worktrees import WorktreeLeaseInput

    # The old lease's hold, return and reclaim go through the real lease
    # API. They run before the review's wake is staged only because the
    # staged wake's review-custody fence (INFRA-361) refuses a cleanup
    # claim; the proof reads the lease journal, not the review rows.
    leases, old_id = lease_on_the_issue(harness, "released")
    leases.record_checkpoint(
        old_id, checkpoint_id="ckpt-403", sha=REVIEWED, message=None
    )
    leases.claim_cleanup(old_id, owner="cleanup-403")
    leases.record_reclaimed(old_id, owner="cleanup-403")
    stage_unknown_outcome(harness)
    new = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=ISSUE,
            repo_path="/repo/demo",
            path="/repo/demo-eng-403-reopened",
            branch=BRANCH,
            remote="origin",
        )
    )
    leases.transfer_writer(
        new.lease_id,
        expected_writer_role="builder",
        expected_writer_ref=None,
        to_writer_role="reviewer",
        to_writer_ref=None,
        observed_head=NEWER,
        tree_clean=True,
        submitted_candidate_sha=NEWER,
    )
    old = lease_state(harness, old_id)
    held = lease_state(harness, new.lease_id)
    assert held[0] == "reviewer" and held[2] == NEWER
    harness.transport.land()

    code, payload = harness.resolve()

    assert code == 0, payload
    assert (payload["resolution"], payload["state"]) == ("merged", "merged")
    assert harness.review_state() == "merged"
    assert harness.settlement_state() == "settled"
    assert after_merge_projected(harness)
    assert lease_state(harness, new.lease_id) == held
    assert lease_state(harness, old_id) == old
    settled = harness.snapshot()
    replay_code, replay = harness.resolve()
    assert replay_code == 0 and replay["state"] == "merged"
    assert harness.snapshot() == settled
    assert lease_state(harness, new.lease_id) == held


def test_resolve_still_refuses_a_reviewer_hold_it_cannot_place(
    harness: Harness,
) -> None:
    """The narrow edge of the rule above: with no journal proof that the
    reviewed candidate's hold ever ended, a Reviewer hold at another sha
    is still the unexplained mismatch it always was. The writer return
    refuses and the post-merge projection stays owed."""

    stage_unknown_outcome(harness)
    _, lease_id = lease_on_the_issue(harness, "never_held")
    held = lease_state(harness, lease_id)
    harness.transport.land()

    code, payload = harness.resolve()

    # The merge itself is a fact and is recorded; only the projection
    # that would return the writer fails (soft) and stays owed.
    assert code == 0, payload
    assert harness.review_state() == "merged"
    assert not after_merge_projected(harness)
    assert lease_state(harness, lease_id) == held
