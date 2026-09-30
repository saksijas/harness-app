"""INFRA-578: the ordinary pull request's pre-merge hold.

A project that sets ``ci_pre_merge_gate`` (``ci: circleci`` only) merges an
ordinary pull request only when the integration branch has no open red
run: ``ci_merge_ledger`` holds no ``failed`` merge, and no ``corrected``
one without a later ``resolved`` merge, on the repository's integration
branch (``integration_head_red``, naming the run's first merge sha). A
merge that implements the run's repair (a ``ci_failure`` correction owning
a red row, or a review correction continuing it) is exempt.

The pull request head's own CI is never waited on, gate on or off
(operator ruling on INFRA-578, 2026-09-27: never hold a merge waiting on
CI; fix forward): a red or pending head merges, and the post-merge ledger
is the CI check.

Every hold is the zero-write ``deferred`` wait of the settle path: the
review stays ``approved``, the settlement returns to ``recorded``, zero
merge PUT is sent, and ``resume_settlements`` / ``merge-settle`` re-reads.

The tests drive the real ``merge-settle`` CLI and ``resume_settlements``
over a real migrated SQLite database and the REAL ``GitHubClient`` (the
:mod:`tests.test_merge_resolve` harness), and ``ReviewService.complete_
review`` -- the settlement ``submit-review`` performs -- through the
:mod:`tests.integration.test_codex_merge_acceptance` harness. That the
head's CI is never read is proven against the REAL
``CircleCiStatusAdapter``/``CircleCiClient`` over a schema-shaped CircleCI
v2 fake (pipelines with ``created_at`` dates and ``vcs`` revision/branch,
workflows, jobs) that records every call.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.circleci import (
    CiCheck,
    CircleCiClient,
    CircleCiResponse,
    CircleCiStatusAdapter,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.github import MergeResult
from hermes_orchestrator.manifests import REWORK_READY, CandidateManifest
from hermes_orchestrator.merge import (
    INTEGRATION_HEAD_RED,
    CiStatusEvidence,
    ProvenMerge,
)
from tests.integration.test_codex_merge_acceptance import (
    GOOD,
    PROJECTS,
    REPOSITORY,
    THIRD,
    Acceptance,
    merge_sha_for,
)
from tests.test_ci_red_base_coverage import (
    BASE_JOBS,
    MERGES,
    Clock,
    _corrections,
    _covered_until_the_fix_is_submitted,
    _harness,
    _ledger,
    _merge,
    _red,
    _retire_by_fix,
    _returned_with_a_review_correction,
    _stage_candidate,
)
from tests.test_merge import open_pull, open_summary
from tests.test_merge_convergence import stage_approved
from tests.test_merge_mergeability_unknown import assert_deferred_wait, assert_merged
from tests.test_merge_resolve import BRANCH, MERGE, REVIEWED, Harness
from tests.test_merge_resolve import harness as harness  # the fixture

SLUG = f"gh/{REPOSITORY}"
#: An older head of the same branch: distinct from REVIEWED, the head merged.
OLDER_HEAD = "0ld403".ljust(40, "5")
GATE = "pull request merge gate"


# -- a schema-shaped CircleCI v2 API --------------------------------------


@dataclass
class CircleCiApi:
    """Stateful CircleCI v2: ``/project/{slug}/pipeline`` (newest first),
    ``/pipeline/{id}/workflow`` and ``/workflow/{id}/job``, answered from
    the current state on every read."""

    pipelines: list[dict[str, Any]] = field(default_factory=list)
    workflows: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    jobs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def pipeline(
        self,
        revision: str,
        *,
        number: int,
        created_at: str,
        workflows: Mapping[str, str],
        branch: str = BRANCH,
    ) -> str:
        """Add one pipeline of ``revision`` whose workflows are
        ``{name: status}``; a failed workflow carries one failed job."""

        pipeline_id = f"{number:08d}-2222-3333-4444-555555555555"
        self.pipelines.insert(
            0,
            {
                "id": pipeline_id,
                "number": number,
                "state": "created",
                "created_at": created_at,
                "vcs": {"revision": revision, "branch": branch},
            },
        )
        self.workflows[pipeline_id] = []
        for index, (name, status) in enumerate(workflows.items()):
            self.add_workflow(pipeline_id, name, status, index=index)
        return pipeline_id

    def add_workflow(
        self, pipeline_id: str, name: str, status: str, *, index: int
    ) -> None:
        workflow_id = f"{pipeline_id[:8]}-bbbb-cccc-dddd-{index:012d}"
        self.workflows[pipeline_id].append(
            {
                "id": workflow_id,
                "name": name,
                "status": status,
                "pipeline_id": pipeline_id,
            }
        )
        self.jobs[workflow_id] = [
            {
                "name": f"{name}-tests",
                "status": "failed" if status == "failed" else "success",
                "job_number": 100 + index,
            }
        ]

    def set_status(self, pipeline_id: str, name: str, status: str) -> None:
        for workflow in self.workflows[pipeline_id]:
            if workflow["name"] == name:
                workflow["status"] = status
                self.jobs[workflow["id"]][0]["status"] = (
                    "failed" if status == "failed" else "success"
                )

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
    ) -> CircleCiResponse:
        assert method == "GET", (method, path)
        self.calls.append(path)
        if path == f"/project/{SLUG}/pipeline":
            branch = (query or {}).get("branch")
            items = [p for p in self.pipelines if p["vcs"]["branch"] == branch]
            return CircleCiResponse(200, {"items": items, "next_page_token": None})
        if path.startswith("/pipeline/") and path.endswith("/workflow"):
            items = self.workflows[path.split("/")[2]]
            return CircleCiResponse(200, {"items": items, "next_page_token": None})
        if path.startswith("/workflow/") and path.endswith("/job"):
            items = self.jobs[path.split("/")[2]]
            return CircleCiResponse(200, {"items": items, "next_page_token": None})
        raise AssertionError(f"unexpected CircleCI call {method} {path}")


def circleci_evidence(api: CircleCiApi, project: ProjectConfig) -> CiStatusEvidence:
    """The production shape (``merge_flow``): the project's CircleCI
    adapter resolving its declared non-blocking workflows by slug, wrapped
    as the ``ci`` merge evidence."""

    names = frozenset(project.ci_non_blocking_workflows)
    return CiStatusEvidence(
        CircleCiStatusAdapter(
            CircleCiClient(transport=api),
            non_blocking_workflows=lambda slug: names if slug == SLUG else frozenset(),
        )
    )


def gate_on(
    monkeypatch: pytest.MonkeyPatch, *, non_blocking: tuple[str, ...] = ()
) -> ProjectConfig:
    gated = PROJECTS["demo"].model_copy(
        update={"ci_pre_merge_gate": True, "ci_non_blocking_workflows": non_blocking}
    )
    monkeypatch.setitem(PROJECTS, "demo", gated)
    return gated


@pytest.fixture
def api() -> CircleCiApi:
    return CircleCiApi()


@pytest.fixture
def gated(monkeypatch: pytest.MonkeyPatch) -> ProjectConfig:
    # Must precede ``harness``: ``ReviewService`` copies its projects map.
    return gate_on(monkeypatch)


@pytest.fixture
def settle_harness(
    gated: ProjectConfig, harness: Harness, api: CircleCiApi
) -> Iterator[Harness]:
    harness.service.merge_evidence = circleci_evidence(api, gated)
    stage_approved(harness)
    harness.transport.puts.append("merge")
    yield harness


def deferred_reason(payload: Any) -> str:
    assert payload[0]["state"] == "deferred", payload
    assert payload[0]["retry_after"] is not None
    return str(payload[0]["reason"])


# -- the exact PR head's CI is never waited on ----------------------------


def test_a_gated_project_never_waits_on_the_head_ci(
    settle_harness: Harness, api: CircleCiApi
) -> None:
    """With the gate on and no red run, a head whose own CI failed merges
    at once: the head's CI is not read at all."""

    api.pipeline(
        REVIEWED, number=71, created_at="2026-08-28T11:40:00Z",
        workflows={"CI": "failed"},
    )  # fmt: skip

    code, payload = settle_harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert api.calls == []
    assert settle_harness.transport.put_count == 1
    assert_merged(settle_harness)


def test_an_ungated_project_is_unchanged(harness: Harness, api: CircleCiApi) -> None:
    """Without ``ci_pre_merge_gate`` a red head is not read at all."""

    harness.service.merge_evidence = circleci_evidence(api, PROJECTS["demo"])
    api.pipeline(
        REVIEWED, number=80, created_at="2026-08-28T11:40:00Z",
        workflows={"CI": "failed"},
    )  # fmt: skip
    stage_approved(harness)
    harness.transport.puts.append("merge")

    code, payload = harness.settle()

    assert code == 0, payload
    assert api.calls == []
    assert_merged(harness)


# -- a red integration head holds every other merge ----------------------


@pytest.fixture
def acceptance(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Acceptance]:
    gate_on(monkeypatch)
    value = Acceptance(tmp_path)
    try:
        yield value
    finally:
        value.close()


def rework_manifest(candidate_sha: str, branch: str, issue: str) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=1,
        event_id="evt-rework-eng-9",
        status=REWORK_READY,
        candidate_sha=candidate_sha,
        base_sha="4" * 40,
        branch=branch,
        linear_issues=(issue,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at="2026-08-28T12:30:00Z",
    )


@pytest.mark.asyncio
async def test_a_red_integration_head_holds_a_second_candidate_then_releases(
    acceptance: Acceptance,
) -> None:
    # ENG-9 (PR 14, head GOOD) merges.
    first = await acceptance.submit("ENG-9", sha=GOOD, pr_number=14)
    assert first.state == "merged"
    red_merge = first.merge_sha
    assert red_merge == merge_sha_for(GOOD)

    # Its merge commit then fails CI on the integration branch.
    acceptance.ci.results[red_merge] = CiCheck(
        outcome="failure", reason="workflow CI failed", evidence=("CI: failed",)
    )
    acceptance.window.reconcile_at_intake("demo")
    assert [item.merge_sha for item in acceptance.window.failed_items("demo")] == [
        red_merge
    ]

    # ENG-11 (PR 15, head THIRD) is admitted
    # (INFRA-249: the failure blocks only ENG-9's branch at intake) and
    # approved -- but its merge waits on the red integration head.
    merges_before = len(acceptance.github.merge_calls)
    held = await acceptance.submit("ENG-11", sha=THIRD, pr_number=15)

    assert held.state == "deferred"
    assert held.reason.startswith(
        f"{GATE}: integration_head evidence {INTEGRATION_HEAD_RED} ("
    )
    assert f"merge {red_merge} of pull request 14 on main" in held.reason
    assert len(acceptance.github.merge_calls) == merges_before
    ledger_before = acceptance.database.execute(
        "SELECT * FROM ci_merge_ledger ORDER BY rowid"
    ).fetchall()

    # A resume while still red holds again and writes no repair work.
    again = await acceptance.service.resume_settlements("demo")
    assert [outcome.state for outcome in again] == ["deferred"]
    assert INTEGRATION_HEAD_RED in again[0].reason
    assert len(acceptance.github.merge_calls) == merges_before
    assert [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT * FROM ci_merge_ledger ORDER BY rowid"
        ).fetchall()
    ] == [tuple(row) for row in ledger_before]

    # ENG-9's authorized rework closes the failure (the production close
    # ``submit-review`` performs at admission). The row leaves ``failed``
    # but the branch is still red: nothing merged green after it, so
    # ENG-11 stays held, naming the same merge, with zero writes.
    rework_sha = "555".ljust(40, "e")
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=GOOD,
        rework=rework_manifest(rework_sha, "feature/eng-9", "ENG-9"),
        correction_id="correction-eng-9",
    )
    assert acceptance.window.failed_items("demo") == ()
    ledger_before = acceptance.database.execute(
        "SELECT * FROM ci_merge_ledger ORDER BY rowid"
    ).fetchall()

    still = await acceptance.service.resume_settlements("demo")

    assert [outcome.state for outcome in still] == ["deferred"]
    assert f"merge {red_merge} of pull request 14 on main" in still[0].reason
    assert len(acceptance.github.merge_calls) == merges_before
    assert [
        tuple(row)
        for row in acceptance.database.execute(
            "SELECT * FROM ci_merge_ledger ORDER BY rowid"
        ).fetchall()
    ] == [tuple(row) for row in ledger_before]

    # The rework lands (its own merge, recorded as the proven merge the
    # settle path records) and its CI settles green: the red run is over
    # and ENG-11 merges. (That a repair merges THROUGH the hold is proven
    # by the red-base tests below.)
    repaired_merge = merge_sha_for(rework_sha)
    acceptance.window.record_merge(
        ProvenMerge(
            project_key="demo",
            repository=REPOSITORY,
            pr_number=16,
            candidate_sha=rework_sha,
            candidate_branch="feature/eng-9",
            merge_sha=repaired_merge,
            integration_branch="main",
            relation="reviewed_tree_equivalent",
        )
    )
    acceptance.ci.results[repaired_merge] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    acceptance.window.reconcile_at_intake("demo")
    assert _ledger(acceptance, repaired_merge)["state"] == "resolved"
    _github_serves_pull(acceptance, "ENG-11", THIRD, 15)

    released = await acceptance.service.resume_settlements("demo")

    assert [outcome.state for outcome in released] == ["merged"]
    assert released[0].merge_sha == merge_sha_for(THIRD)
    assert acceptance.github.merge_calls[-1]["expected_head_sha"] == THIRD


# -- a merge that repairs a red row is not held by it ---------------------

PENDING = CiCheck(outcome="nonterminal", reason="no pipeline yet")
GREEN = CiCheck(outcome="success", reason="all workflows succeeded")


def _github_serves(acceptance: Acceptance, name: str) -> None:
    """Point the fake GitHub back at held merge ``name``'s open pull
    request (``Acceptance.prepare`` serves only the latest candidate's)."""

    issue_id, sha, pr_number = MERGES[name]
    _github_serves_pull(acceptance, issue_id, sha, pr_number)


def _github_serves_pull(
    acceptance: Acceptance, issue_id: str, sha: str, pr_number: int
) -> None:
    branch = f"feature/{issue_id.lower()}"
    acceptance.github.open_pulls = (
        open_summary(number=pr_number, head_sha=sha, head_ref=branch),
    )
    acceptance.github.full_pulls = {
        pr_number: open_pull(number=pr_number, head_sha=sha, head_ref=branch)
    }
    acceptance.github.merge_result = MergeResult(
        merge_sha_for(sha), already_merged=False
    )


def _turn_gate_on(acceptance: Acceptance, monkeypatch: pytest.MonkeyPatch) -> None:
    gated = gate_on(monkeypatch)
    monkeypatch.setitem(acceptance.service._projects, "demo", gated)


def _held_by(outcome: Any, merge_sha: str) -> None:
    assert outcome.state == "deferred", outcome
    assert outcome.reason.startswith(
        f"{GATE}: integration_head evidence {INTEGRATION_HEAD_RED} ("
    )
    assert f"merge {merge_sha} " in outcome.reason


@pytest.fixture
def streak(tmp_path: Path) -> Iterator[Acceptance]:
    """An ungated composition: the red-base streak is built before the
    gate turns on (a streak that rode in while the base's CI was still
    pending looks the same)."""

    value = Acceptance(tmp_path)
    try:
        yield value
    finally:
        value.close()


@pytest.mark.asyncio
async def test_the_red_base_fix_merges_through_the_red_head_then_settles_it(
    streak: Acceptance, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique scenario A: B is covered by A's red base; A's correction is
    retired to its fix F (A's issue and branch). F merges although B is
    red; an unrelated C still waits, and F's green CI settles the streak
    and releases C."""

    clock = Clock(monkeypatch)
    tick, _delivery, lead = _harness(streak, clock)
    a, b, correction_id = await _covered_until_the_fix_is_submitted(
        streak, tick, clock, lead
    )
    assert [item.merge_sha for item in streak.window.failed_items("demo")] == [
        b.merge_sha
    ]
    _turn_gate_on(streak, monkeypatch)

    # An unrelated candidate waits on the red run, named by its root: A's
    # merge is ``corrected`` (covering B) and nothing after it resolved.
    clock.advance(7)
    _stage_candidate(streak, MERGES["C"][0], MERGES["C"][1])
    held = await streak.submit(
        MERGES["C"][0], sha=MERGES["C"][1], pr_number=MERGES["C"][2]
    )
    _held_by(held, a.merge_sha)
    merges_before = len(streak.github.merge_calls)

    # A's fix merges through the same red head: it implements the
    # correction that owns B's repair (the red_base owner).
    fix = await _merge(streak, clock, "F", PENDING)
    assert len(streak.github.merge_calls) == merges_before + 1
    assert streak.github.merge_calls[-1]["expected_head_sha"] == MERGES["F"][1]
    assert lead.get(correction_id).state == "resolved"

    # F's own CI comes back green: B's streak settles through F.
    streak.ci.results[fix.merge_sha] = GREEN
    report = await tick.tick_project("demo")

    assert report.resolved == (fix.merge_sha,)
    assert report.failed == ()
    assert streak.window.failed_items("demo") == ()
    assert _ledger(streak, b.merge_sha)["state"] == "corrected"
    for outcome in (a, b):
        lineage = streak.window.resolve_lineage("demo", outcome.merge_sha)
        assert lineage.terminal == fix.merge_sha
        assert lineage.terminal_state == "resolved"
    assert b.review_id in report.settled_reviews
    assert len(_corrections(streak)) == 1

    # The head is green: the held candidate merges on the next resume.
    _github_serves(streak, "C")
    released = await streak.service.resume_settlements("demo")
    assert [outcome.state for outcome in released] == ["merged"]
    assert streak.github.merge_calls[-1]["expected_head_sha"] == MERGES["C"][1]


@pytest.mark.asyncio
async def test_a_returned_fix_resubmitted_merges_through_the_red_run(
    streak: Acceptance, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique finding 2: A's fix F is returned with a review correction
    that continues A's repair; its resubmission G (A's issue and branch)
    implements that review correction, so it merges through the red run
    while an unrelated C waits. B stays covered by A's repair the whole
    time, there is only ever one ``ci_failure`` repair lane, and G's green
    CI settles the run and releases C."""

    clock = Clock(monkeypatch)
    tick, _delivery, lead = _harness(streak, clock)
    a, b, correction_id, review_correction = await _returned_with_a_review_correction(
        streak, tick, clock, lead
    )
    _turn_gate_on(streak, monkeypatch)

    def one_repair_lane() -> None:
        [only] = _corrections(streak)
        assert str(only["correction_id"]) == correction_id
        assert streak.database.scalar("SELECT COUNT(*) FROM ci_repair_wakes") == 1

    # The returned fix keeps B covered; an unrelated C waits on the run.
    clock.advance(1)
    report = await tick.tick_project("demo")
    assert report.covered_by_red_base == ((b.merge_sha, a.merge_sha),)
    assert report.registered_repairs == ()
    clock.advance(7)
    _stage_candidate(streak, MERGES["C"][0], MERGES["C"][1])
    held = await streak.submit(
        MERGES["C"][0], sha=MERGES["C"][1], pr_number=MERGES["C"][2]
    )
    _held_by(held, a.merge_sha)
    merges_before = len(streak.github.merge_calls)

    # G is submitted for the review correction and merges through the run.
    _retire_by_fix(streak, lead, review_correction, MERGES["G"][1])
    resubmitted = await _merge(streak, clock, "G", PENDING)
    assert len(streak.github.merge_calls) == merges_before + 1
    assert streak.github.merge_calls[-1]["expected_head_sha"] == MERGES["G"][1]
    one_repair_lane()

    # G's merge is the red run's newer head: B is bound to it
    # (``successful_successor``, still ``corrected``, not green), so while
    # G's CI runs nothing is registered or routed and C still waits.
    clock.advance(1)
    report = await tick.tick_project("demo")
    assert _ledger(streak, b.merge_sha)["state"] == "corrected"
    assert streak.window.failed_items("demo") == ()
    assert report.registered_repairs == ()
    assert report.builder_routes == ()
    one_repair_lane()
    _github_serves(streak, "C")
    again = await streak.service.resume_settlements("demo")
    assert [outcome.state for outcome in again] == ["deferred"]
    _held_by(again[0], a.merge_sha)

    # G's CI settles green: the run is over and C merges.
    streak.ci.results[resubmitted.merge_sha] = GREEN
    report = await tick.tick_project("demo")
    assert report.resolved == (resubmitted.merge_sha,)
    assert report.failed == ()
    assert streak.window.failed_items("demo") == ()
    one_repair_lane()
    _github_serves(streak, "C")
    released = await streak.service.resume_settlements("demo")
    assert [outcome.state for outcome in released] == ["merged"]
    assert streak.github.merge_calls[-1]["expected_head_sha"] == MERGES["C"][1]


@pytest.mark.asyncio
async def test_two_red_rows_on_different_branches_each_admit_their_own_rework(
    acceptance: Acceptance, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique scenario B: X (A's branch) and Y (B's branch) are both
    ``failed``, each with its own Builder correction. X's rework merges
    while both are red, then Y's rework merges while both are still red
    (neither waits on the other's repair); an unrelated candidate waits,
    and green CI on the reworks clears both rows."""

    clock = Clock(monkeypatch)
    tick, _delivery, lead = _harness(acceptance, clock)
    # Production wiring (``merge_flow``): the intake gate admits a rework
    # authorized by the failure's correction on the failed branch.
    acceptance.admission._intake_gate._gates[0]._corrections = lead

    # X merges first but its CI is still running when Y's fails: Y's
    # failure has no newer head to supersede it, and X's then has none.
    x = await _merge(acceptance, clock, "A", PENDING)
    y = await _merge(acceptance, clock, "B", _red("B", *BASE_JOBS))
    first = await tick.tick_project("demo")
    assert first.failed == (y.merge_sha,)
    x_red = _red("A", "Smoke Tests", "Contract Tests")
    acceptance.ci.results[x.merge_sha] = x_red
    assert acceptance.window.record_postmerge_failure(
        "demo", x.merge_sha, reason=x_red.reason, evidence=x_red.evidence
    )
    second = await tick.tick_project("demo")
    assert second.registered_repairs == (x.merge_sha,)
    # X's repair is judgment-bearing: the Merger escalates it to the
    # Builder (``ci-repair-escalate``), a ``ci_failure`` correction too.
    with acceptance.database.transaction() as connection:
        acceptance.service.escalate_ci_failure_in(
            connection, "demo", x.merge_sha, reason="needs the Builder"
        )
    failed = {item.merge_sha for item in acceptance.window.failed_items("demo")}
    assert failed == {x.merge_sha, y.merge_sha}
    by_issue = {str(row["issue_id"]): row for row in _corrections(acceptance)}
    assert set(by_issue) == {MERGES["A"][0], MERGES["B"][0]}

    # An unrelated candidate waits on the red head.
    clock.advance(7)
    _stage_candidate(acceptance, MERGES["C"][0], MERGES["C"][1])
    held = await acceptance.submit(
        MERGES["C"][0], sha=MERGES["C"][1], pr_number=MERGES["C"][2]
    )
    assert held.state == "deferred"
    assert INTEGRATION_HEAD_RED in held.reason

    # X's rework (F: X's issue and branch, a new candidate) merges while
    # both rows are red.
    fx = await _merge(acceptance, clock, "F", PENDING)
    failed = {item.merge_sha for item in acceptance.window.failed_items("demo")}
    assert failed == {x.merge_sha, y.merge_sha}

    # Y's rework (Y's issue and branch) merges too, Y still red.
    fy_issue, fy_sha, fy_pr = MERGES["B"][0], "f7" + "3650".ljust(38, "7"), 3871
    clock.advance(7)
    _stage_candidate(acceptance, fy_issue, fy_sha)
    fy = await acceptance.submit(fy_issue, sha=fy_sha, pr_number=fy_pr)
    assert fy.state == "merged", fy
    assert acceptance.github.merge_calls[-1]["expected_head_sha"] == fy_sha
    # (FY's intake reconciliation already bound X to FX, its newer head.)
    assert [item.merge_sha for item in acceptance.window.failed_items("demo")] == [
        y.merge_sha
    ]

    acceptance.ci.results[fx.merge_sha] = GREEN
    acceptance.ci.results[fy.merge_sha] = GREEN
    await tick.tick_project("demo")
    assert acceptance.window.failed_items("demo") == ()
    for merge_sha in (fx.merge_sha, fy.merge_sha):
        assert _ledger(acceptance, merge_sha)["state"] == "resolved"
    _github_serves(acceptance, "C")
    released = await acceptance.service.resume_settlements("demo")
    assert [outcome.state for outcome in released] == ["merged"]
    assert acceptance.github.merge_calls[-1]["expected_head_sha"] == MERGES["C"][1]


def _stale_failed_row(
    harness: Harness, *, integration_branch: str, repository: str = REPOSITORY
) -> None:
    """A ``failed`` ledger row left from another integration branch (or
    another repository) of the same project."""

    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger (project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, reason, packet_json, recorded_at, updated_at) "
            "VALUES ('demo', ?, ?, 9, ?, ?, 'feature/old', 'failed', "
            "'workflow CI failed', NULL, '2026-08-01T00:00:00+00:00', "
            "'2026-08-01T00:00:00+00:00')",
            (
                "01d" + integration_branch.encode().hex()[:37].ljust(37, "0"),
                repository,
                integration_branch,
                "0ldc" + "0" * 36,
            ),
        )


def test_a_failed_row_on_another_integration_branch_does_not_hold(
    settle_harness: Harness,
) -> None:
    _stale_failed_row(settle_harness, integration_branch="release/old")
    _stale_failed_row(
        settle_harness, integration_branch="main", repository="j-paterson/other"
    )

    code, payload = settle_harness.settle()

    assert code == 0, payload
    assert (payload[0]["state"], payload[0]["merge_sha"]) == ("merged", MERGE)
    assert settle_harness.transport.put_count == 1
    assert settle_harness.review_state() == "merged"
    assert settle_harness.settlement_state() == "settled"
    assert (MERGE, REVIEWED) in settle_harness.ledger_rows()


def test_the_same_failed_row_on_the_integration_branch_holds(
    settle_harness: Harness,
) -> None:
    """Control for the test above: only the branch/repository scope
    exempts it."""

    _stale_failed_row(settle_harness, integration_branch="main")

    code, payload = settle_harness.settle()

    assert code == 1
    assert INTEGRATION_HEAD_RED in deferred_reason(payload)
    assert_deferred_wait(settle_harness)


# -- configuration ----------------------------------------------------------


def test_the_gate_requires_circleci() -> None:
    with pytest.raises(ValueError, match="ci_pre_merge_gate"):
        ProjectConfig(
            linear_team="infrastructure",
            repo_path=Path("/repo/demo"),
            integration_branch="main",
            github_repo=REPOSITORY,
            ci="none",
            ci_pre_merge_gate=True,
        )
    assert (
        ProjectConfig(
            linear_team="infrastructure",
            repo_path=Path("/repo/demo"),
            integration_branch="main",
            github_repo=REPOSITORY,
            ci="circleci",
            ci_pre_merge_gate=True,
        ).ci_pre_merge_gate
        is True
    )
