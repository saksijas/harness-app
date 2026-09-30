"""INFRA-420: ``candidate submit`` of a descendant onto an approved,
unmerged ancestor.

The incident: candidate A was approved, its merge met a full merge window,
and the Builder pushed a descendant B to the same branch and pull request.
``candidate submit`` refused ("expected one outstanding wake for the
Sol-owned ancestor candidate") and the Builder had to force the branch back
to A. The rule now: B is accepted while A is neither merged nor merging, and
in the same transaction A's wake is retired AND its verdict is settled
``superseded_by_descendant`` so A's approval can never merge B's commits.

Every scenario runs ``cli.main candidate submit`` against a real git
repository and the real state database.
"""

from __future__ import annotations

import json
import types
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.test_cli import (
    SUBMIT_NOW,
    _bound_candidate_lane,
    _git,
    _rev_parse,
    _SubmitDeliverer,
    _SubmitMerger,
    _SubmitRpc,
    base_arguments,
    invoke,
)

_WATCHED = (
    "wake_deliveries",
    "submitted_verdicts",
    "worktree_leases",
    "reviews",
    "merge_settlements",
    "ci_merge_ledger",
    "events",
)


@dataclass
class _Scenario:
    configured: tuple[Path, Path]
    database: Any
    leases: Any
    lease_id: str
    ancestor: str
    descendant: str
    deliverer: _SubmitDeliverer

    def submit(self) -> Any:
        return invoke(
            [*base_arguments(self.configured), "candidate", "submit", "ENG-9", "--json"]
        )

    def snapshot(self) -> dict[str, list[tuple[Any, ...]]]:
        return {
            table: [
                tuple(row)
                for row in self.database.execute(
                    f"SELECT * FROM {table} ORDER BY rowid"
                ).fetchall()
            ]
            for table in _WATCHED
        }

    def wake(self) -> dict[str, Any]:
        return dict(
            self.database.execute(
                "SELECT * FROM wake_deliveries WHERE event_id = 'old-event'"
            ).fetchone()
        )

    def verdict(self) -> dict[str, Any]:
        return dict(
            self.database.execute(
                "SELECT * FROM submitted_verdicts WHERE event_id = 'old-event'"
            ).fetchone()
        )

    def superseded_events(self) -> list[dict[str, Any]]:
        return [
            json.loads(row["payload_json"])
            for row in self.database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'candidate.superseded_by_descendant' ORDER BY rowid"
            ).fetchall()
        ]


def _insert(database: Any, table: str, **values: Any) -> None:
    """Insert one row, filling every other NOT NULL column with a filler so
    the scenario names only the columns the rule reads."""

    columns = dict(values)
    for info in database.execute(f"PRAGMA table_info({table})").fetchall():
        name = str(info["name"])
        if name in columns or not info["notnull"] or info["dflt_value"] is not None:
            continue
        columns[name] = 1 if "INT" in str(info["type"]).upper() else "x"
    names = ", ".join(columns)
    marks = ", ".join("?" for _ in columns)
    with database.transaction() as connection:
        connection.execute(
            f"INSERT INTO {table}({names}) VALUES ({marks})", tuple(columns.values())
        )


def _scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    wake_state: str,
    verdict_state: str | None,
    result_kind: str | None = None,
    window_waiting: bool = False,
    verdict: str = "approved",
) -> _Scenario:
    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.codex_merger import MERGE_WINDOW_WAITING_EVENT
    from hermes_orchestrator.config import ProjectConfig
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.emission import CandidateEmitter
    from hermes_orchestrator.events import EventInput, EventStore
    from hermes_orchestrator.git import SubprocessGitRunner
    from hermes_orchestrator.worktrees import WorktreeLeases

    configured, repository, lane_path = _bound_candidate_lane(tmp_path)
    _repo_root, state_dir = configured
    database = Database.open(state_dir / "state.db")
    events = EventStore(database)
    leases = WorktreeLeases(database, events=events)
    lease = next(row for row in leases.active("demo") if row.issue_id == "ENG-9")
    ancestor = _rev_parse(lane_path, "HEAD")
    leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr_demo:1",
        observed_head=ancestor,
        tree_clean=True,
        submitted_candidate_sha=ancestor,
    )
    stamp = SUBMIT_NOW.isoformat()
    _insert(
        database,
        "wake_deliveries",
        project_key="demo",
        event_id="old-event",
        status="FABLE_READY",
        issue_id="ENG-9",
        candidate_sha=ancestor,
        base_sha=_rev_parse(repository, "HEAD"),
        branch="feature/eng-9",
        manifest_path=str(state_dir / "manifests" / "old.json"),
        manifest_digest="a" * 64,
        manifest_mode=384,
        state=wake_state,
        created_at=stamp,
        updated_at=stamp,
    )
    if verdict_state is not None:
        approved = {
            "verdict": verdict,
            "repository": "owner/demo",
            "branch": "feature/eng-9",
            "reviewed_sha": ancestor,
            "packets": [],
        }
        result = None
        if result_kind is not None:
            result = json.dumps(
                {
                    "project_key": "demo",
                    "kind": result_kind,
                    "event_id": "old-event",
                    "issue_id": "ENG-9",
                    "reason": "two merged candidates are still unresolved",
                    "review_id": None,
                    "merge_sha": None,
                },
                sort_keys=True,
            )
        _insert(
            database,
            "submitted_verdicts",
            event_id="old-event",
            project_key="demo",
            issue_id="ENG-9",
            candidate_sha=ancestor,
            reviewed_thread_id="thr_demo",
            reviewed_generation=1,
            verdict_json=json.dumps(approved, sort_keys=True),
            state=verdict_state,
            result_json=result,
            created_at=stamp,
            updated_at=stamp,
        )
    if window_waiting:
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type=MERGE_WINDOW_WAITING_EVENT,
                    aggregate_type="wake_delivery",
                    aggregate_id="wake:demo:old-event",
                    correlation_id="old-event",
                    actor="merger_turns",
                    payload={"project_key": "demo", "issue_id": "ENG-9"},
                ),
            )

    (lane_path / "late.py").write_text("fixed = True\n", encoding="utf-8")
    _git(lane_path, "add", "late.py")
    _git(lane_path, "commit", "-m", "descendant of the approved candidate")
    _git(lane_path, "push", "origin", "feature/eng-9")
    descendant = _rev_parse(lane_path, "HEAD")

    deliverer = _SubmitDeliverer()
    (state_dir / "manifests").mkdir(parents=True, exist_ok=True)

    def flow(_settings: object, _runtime: object) -> object:
        emitter = CandidateEmitter(
            projects={
                "demo": ProjectConfig(
                    linear_team="ENG",
                    repo_path=repository,
                    integration_branch="main",
                    github_repo="owner/demo",
                )
            },
            git=SubprocessGitRunner(),
            manifest_root=state_dir / "manifests",
            delivery=deliverer,
            now=lambda: SUBMIT_NOW,
            lease_transfer=leases,
            reviewer_ref=lambda _project: "thr_demo:1",
        )
        return types.SimpleNamespace(
            emitter=emitter, rpc=_SubmitRpc(), merger=_SubmitMerger()
        )

    monkeypatch.setattr(cli_module, "_open_merge_flow", flow)
    return _Scenario(
        configured=configured,
        database=database,
        leases=leases,
        lease_id=lease.lease_id,
        ancestor=ancestor,
        descendant=descendant,
        deliverer=deliverer,
    )


def _assert_accepted(scenario: _Scenario, result: Any) -> None:
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["candidate_sha"] == scenario.descendant
    # The descendant went out through the ordinary path, exactly once ...
    assert [event.candidate_sha for _key, event in scenario.deliverer.events] == [
        scenario.descendant
    ]
    # ... the ancestor's wake is retired, and the writer was returned and
    # then handed over for the DESCENDANT (one generation each way).
    assert scenario.wake()["state"] == "completed"
    lease = scenario.leases.get(scenario.lease_id)
    assert lease.writer_role == "reviewer"
    assert lease.submitted_candidate_sha == scenario.descendant


@pytest.mark.parametrize(
    "window_waiting",
    [
        pytest.param(True, id="waiting-for-the-merge-window"),
        # The Builder pushed the descendant before the approval's first
        # admission: ``candidate is not the current branch head`` answers
        # the non-settling ``admission_race`` forever, with no journal.
        pytest.param(False, id="admission-race-head-moved"),
    ],
)
def test_descendant_onto_an_approved_unmerged_ancestor_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, window_waiting: bool
) -> None:
    scenario = _scenario(
        tmp_path,
        monkeypatch,
        wake_state="delivered",
        verdict_state="submitted",
        window_waiting=window_waiting,
    )
    generation = scenario.leases.get(scenario.lease_id).writer_generation

    result = scenario.submit()

    _assert_accepted(scenario, result)
    assert scenario.leases.get(scenario.lease_id).writer_generation == generation + 2
    # The old approval is neutralized in place: settled, non-merging, and
    # never 'submitted' again -- nothing periodic can select it.
    verdict = scenario.verdict()
    assert verdict["state"] == "settled"
    settled = json.loads(verdict["result_json"])
    assert settled["kind"] == "superseded_by_descendant"
    assert settled["merge_sha"] is None and settled["review_id"] is None
    assert scenario.ancestor in settled["reason"]
    assert scenario.descendant in settled["reason"]
    assert json.loads(verdict["verdict_json"])["verdict"] == "approved"
    (event,) = scenario.superseded_events()
    assert event["superseded_candidate_sha"] == scenario.ancestor
    assert event["replacement_candidate_sha"] == scenario.descendant
    assert event["superseded_wake_state"] == "delivered"
    assert event["superseded_verdict_retired"] is True

    # A replay submits the same descendant and retires nothing twice.
    replay = scenario.submit()
    assert replay.exit_code == 0, replay.output
    assert len(scenario.superseded_events()) == 1
    assert scenario.verdict() == verdict
    scenario.database.close()


@pytest.mark.parametrize(
    "spelling", ["ACCEPT", "ACCEPT_WITH_REVIEWER_FIX"]
)
def test_a_raw_reviewer_spelling_of_the_approval_is_still_an_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    """First critique, MINOR: ``_persist_verdict`` falls back to the RAW
    pre-parse document when the parsed one has no JSON of its own, and a
    raw reviewer document legally spells the approval ``ACCEPT`` or
    ``ACCEPT_WITH_REVIEWER_FIX`` (``verdicts.VERDICT_LABELS``). Compared
    to the literal ``approved``, that ancestor read as NOT approved, and
    the Builder got a refusal naming ``merger-turn`` -- which returns
    ``merge_window_waiting`` and changes nothing, so it could never clear.
    Every spelling normalizes to the same durable value."""

    scenario = _scenario(
        tmp_path,
        monkeypatch,
        wake_state="delivered",
        verdict_state="submitted",
        window_waiting=True,
        verdict=spelling,
    )

    result = scenario.submit()

    _assert_accepted(scenario, result)
    verdict = scenario.verdict()
    assert verdict["state"] == "settled"
    assert json.loads(verdict["result_json"])["kind"] == "superseded_by_descendant"
    scenario.database.close()


@pytest.mark.parametrize("result_kind", ["deferred", "blocked_prior_failure"])
def test_descendant_onto_a_legacy_deferred_ancestor_is_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, result_kind: str
) -> None:
    scenario = _scenario(
        tmp_path,
        monkeypatch,
        wake_state="deferred",
        verdict_state="settled",
        result_kind=result_kind,
    )
    verdict = scenario.verdict()

    result = scenario.submit()

    _assert_accepted(scenario, result)
    # Already settled with a non-merging result: left byte-identical.
    assert scenario.verdict() == verdict
    (event,) = scenario.superseded_events()
    assert event["superseded_wake_state"] == "deferred"
    assert event["superseded_verdict_retired"] is False
    scenario.database.close()


def _assert_refused_with_zero_writes(
    scenario: _Scenario, before: dict[str, Any], result: Any, code: str
) -> None:
    assert result.exit_code == 1
    assert f"candidate submission refused ({code})" in result.stderr
    assert scenario.ancestor in result.stderr
    assert scenario.snapshot() == before
    assert scenario.deliverer.events == []
    assert scenario.leases.get(scenario.lease_id).submitted_candidate_sha == (
        scenario.ancestor
    )


@pytest.mark.parametrize("proof", ["review", "settlement", "ledger"])
def test_descendant_onto_a_merged_ancestor_is_refused_with_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proof: str
) -> None:
    # The window-waiting shape is the one the rule would otherwise ACCEPT:
    # any durable proof of the merge refuses first.
    scenario = _scenario(
        tmp_path,
        monkeypatch,
        wake_state="delivered",
        verdict_state="submitted",
        window_waiting=True,
    )
    if proof == "review":
        _insert(
            scenario.database,
            "reviews",
            project_key="demo",
            issue_id="ENG-9",
            event_id="old-event",
            reviewed_sha=scenario.ancestor,
            state="merged",
        )
    elif proof == "settlement":
        _insert(
            scenario.database,
            "merge_settlements",
            project_key="demo",
            issue_id="ENG-9",
            event_id="old-event",
            candidate_sha=scenario.ancestor,
            path="guarded",
            state="settled",
        )
    else:
        _insert(
            scenario.database,
            "ci_merge_ledger",
            project_key="demo",
            merge_sha="e" * 40,
            candidate_sha=scenario.ancestor,
            state="unresolved",
        )
    before = scenario.snapshot()

    result = scenario.submit()

    _assert_refused_with_zero_writes(scenario, before, result, "ancestor_merged")
    assert "is already merged" in result.stderr
    assert "branch the new commits from origin/main" in result.stderr
    scenario.database.close()


@pytest.mark.parametrize("claim", ["live", "expired", "recorded"])
def test_descendant_onto_a_merging_ancestor_is_refused_naming_the_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, claim: str
) -> None:
    scenario = _scenario(
        tmp_path,
        monkeypatch,
        wake_state="delivered",
        verdict_state="submitted",
        window_waiting=True,
    )
    now = datetime.now(UTC)
    expires = {
        "live": (now + timedelta(minutes=10)).isoformat(),
        "expired": (now - timedelta(minutes=10)).isoformat(),
        "recorded": None,
    }[claim]
    _insert(
        scenario.database,
        "merge_settlements",
        settlement_id="settle-old",
        project_key="demo",
        issue_id="ENG-9",
        event_id="old-event",
        candidate_sha=scenario.ancestor,
        path="guarded",
        state="recorded" if claim == "recorded" else "merging",
        owner_token=None if claim == "recorded" else "owner",
        lease_expires_at=expires,
    )
    before = scenario.snapshot()

    result = scenario.submit()

    _assert_refused_with_zero_writes(scenario, before, result, "ancestor_merging")
    assert "settle-old" in result.stderr
    assert "wait for it to finish" in result.stderr
    assert "merge-settle --project demo" in result.stderr
    if claim == "live":
        assert f"merging under a live claim until {expires}" in result.stderr
    else:
        assert "re-driven automatically" in result.stderr
    scenario.database.close()


@pytest.mark.parametrize(
    ("wake_state", "verdict"),
    [
        # Admitted with a verdict: the settlement (and its merge) is in flight.
        ("admitted", "approved"),
        # Findings the lead has not received yet must not be dropped.
        ("delivered", "corrections_required"),
    ],
)
def test_descendant_onto_a_settling_ancestor_stays_refused_with_zero_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wake_state: str, verdict: str
) -> None:
    scenario = _scenario(
        tmp_path,
        monkeypatch,
        wake_state=wake_state,
        verdict_state="submitted",
        verdict=verdict,
    )
    before = scenario.snapshot()

    result = scenario.submit()

    assert result.exit_code == 1
    assert "already has a submitted Sol verdict" in result.stderr
    assert f"its wake is '{wake_state}'" in result.stderr
    assert "`merger-turn --project demo` settles it now" in result.stderr
    assert scenario.snapshot() == before
    assert scenario.deliverer.events == []
    scenario.database.close()
