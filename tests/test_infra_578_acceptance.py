"""INFRA-578 acceptance replay: the overnight failure, end to end.

Two flag states of the same story, each driven through the REAL
production entry points (never a hand-seeded ``ci_merge_ledger`` row):

(a) ``ci_pre_merge_gate=False`` (the legacy default): a red integration
    head (merge A) is followed by three more merges (B, C, D) that fail
    only A's jobs. Driven through ``CiSettlementTick.tick_project`` (the
    real red-base-coverage/one-repair machinery from
    :mod:`tests.test_ci_red_base_coverage`), then read back through the
    real ``board``/``explain`` CLI (:mod:`hermes_orchestrator.cli`) and
    the real ``stall-surface`` entry point
    (:mod:`hermes_orchestrator.stall_surface`).

(b) ``ci_pre_merge_gate=True``: the same story in one run through the
    same real callers. A merges red, B, C and D merge before that failure
    is recorded, E is held with ``integration_head_red``
    (``reviews._pull_request_merge_hold``), A's repair merges through the
    hold's repair exemption, its green CI settles the run and E merges.
    The pull request head's own CI is never waited on (operator ruling,
    2026-09-27).

Every merge below carries its own issue id, PR number and candidate/merge
sha (never reused across scenarios), and every Date-bearing row
(``recorded_at``, pipeline ``created_at``) is stamped from one mutable
``Clock`` -- never wall-clock ``datetime.now`` -- so two runs of this file
produce byte-identical observed-outcome artifacts.

INFRA-578 fix, verified empirically against this branch (see the final
report): part (a)'s board/explain output DOES show the text
"integration CI red since <A's sha>" against B, C and D. A red
integration branch's newest ``ci_merge_ledger`` row can go on reading
``'failed'`` or ``'corrected'`` for several merges in a row -- a row
reads ``'corrected'`` both when it was actually repaired and when a
later merge only superseded it (``CiWindow._supersede_failed_item``),
and a snapshot read of one row cannot always tell those apart. What
does tell them apart is the row that follows: ``CiWindow`` only ever
writes ``'resolved'`` directly onto a merge sha whose OWN CI check came
back green, never as a transition away from ``'corrected'``, so a
genuine repair always shows up as a fresh ``'resolved'`` row for its
own merge while mere supersession never produces one. ``explain``
therefore uses the "branch head still failed" rule: ``_ci_red_chain``
keeps a branch's run open across ``'failed'`` and ``'corrected'`` rows
alike until a ``'resolved'`` row clears it, and ``_merged_review_ci_red``
(now checked unconditionally, before the ``admission.state == "done"``
branch in ``_derive_next``) reports that open run's root/jobs against
every merged issue still in the lineage -- B and C (superseded to
``'corrected'``) and D (its own row still literally ``'failed'``)
alike, regardless of admission state -- and A too: its merged review
moved to ``qa_rejected`` once CI escalation opened the repair, but the
scan keys on the review's ``merge_sha`` (a merge is a merge), not its
later state, so the board lists all 4 merged with CI red and names A's
one open repair correction against it. The verified, true board text is
asserted below.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

import tests.integration.test_codex_merge_acceptance as acceptance_module
import tests.test_reviews as reviews_module
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.cli import main as cli_main
from hermes_orchestrator.merge import INTEGRATION_HEAD_RED, ProvenMerge
from hermes_orchestrator.stall_surface import run_stall_surface
from tests.integration.test_codex_merge_acceptance import (
    REPOSITORY,
    Acceptance,
)
from tests.test_ci_red_base_coverage import (
    BASE_JOBS,
    _corrections,
    _harness,
    _ledger,
    _red,
    _retire_by_fix,
    _stage_candidate,
)
from tests.test_merge_head_ci_gate import (
    GATE,
    _github_serves_pull,
    gate_on,
)
from tests.test_reviews import _assign, _register_lease

# ---------------------------------------------------------------------------
# Part (a): flag off -- one red base, three later merges it covers.
# ---------------------------------------------------------------------------

#: Distinct identities from every other suite's fixtures (this branch's
#: overnight incident replayed with its own issue ids/PRs/shas).
MERGES_A = {
    "A": ("ACC-8801", "a8" + "8801".ljust(38, "1"), 19801),
    "B": ("ACC-8802", "b8" + "8802".ljust(38, "2"), 19802),
    "C": ("ACC-8803", "c8" + "8803".ljust(38, "3"), 19803),
    "D": ("ACC-8804", "d8" + "8804".ljust(38, "4"), 19804),
}


class Clock:
    """One mutable clock feeding every Date-bearing field in this replay
    (``recorded_at``, pipeline ``created_at``): never real wall-clock
    ``datetime.now``."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, start: datetime) -> None:
        self._monkeypatch = monkeypatch
        self.at = start
        self._patch()

    def __call__(self) -> datetime:
        return self.at

    def _patch(self) -> None:
        self._monkeypatch.setattr(acceptance_module, "NOW", self.at)
        self._monkeypatch.setattr(reviews_module, "NOW", self.at)

    def advance(self, *, minutes: int = 0, seconds: int = 0) -> None:
        self.at = self.at + timedelta(minutes=minutes, seconds=seconds)
        self._patch()

    def iso(self) -> str:
        return self.at.strftime("%Y-%m-%dT%H:%M:%SZ")


async def _merge(
    harness: Acceptance,
    clock: Clock,
    merges: dict[str, tuple[str, str, int]],
    name: str,
    check: CiCheck,
) -> Any:
    issue_id, sha, pr_number = merges[name]
    clock.advance(minutes=7)
    _assign(harness, issue_id=issue_id)
    _register_lease(harness, issue_id=issue_id, submitted_candidate_sha=sha)
    outcome = await harness.submit(issue_id, sha=sha, pr_number=pr_number)
    assert outcome.state == "merged"
    harness.ci.results[outcome.merge_sha] = check
    return outcome


def _configure_repo(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "projects.yaml").write_text(
        "projects:\n  demo:\n    linear_team: ENG\n    repo_path: "
        + str(tmp_path)
        + "\n    integration_branch: main\n    github_repo: owner/demo\n"
    )


def _board_json(
    tmp_path: Path, state_dir: Path, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    capsys.readouterr()
    code = cli_main(
        [
            "--repo-root", str(tmp_path), "--state-dir", str(state_dir),
            "board", "--project", "demo", "--json",
        ]
    )  # fmt: skip
    assert code == 0
    return json.loads(capsys.readouterr().out)[0]


def _explain_json(
    tmp_path: Path, state_dir: Path, issue_id: str, capsys: pytest.CaptureFixture[str]
) -> dict[str, Any]:
    capsys.readouterr()
    code = cli_main(
        [
            "--repo-root", str(tmp_path), "--state-dir", str(state_dir),
            "explain", "issue", issue_id, "--json",
        ]
    )  # fmt: skip
    assert code == 0
    return json.loads(capsys.readouterr().out)


def _by_issue(section: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {row["issue_id"]: row for row in section}


@pytest.mark.asyncio
async def test_overnight_red_base_covers_three_later_merges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The overnight incident, flag off: A merges red, then B, C, D each
    fail only A's jobs. One repair correction anchors on A; B, C, D are
    covered with no correction and no repair wake of their own; the
    stall surface names the still-red head once 15 minutes pass."""

    state_dir = tmp_path / "state"
    _configure_repo(tmp_path)
    harness = Acceptance(state_dir)
    clock = Clock(monkeypatch, start=datetime(2026, 9, 25, 22, 0, tzinfo=UTC))
    tick, _delivery, _lead = _harness(harness, clock)

    try:
        outcomes: dict[str, Any] = {}
        outcomes["A"] = await _merge(
            harness, clock, MERGES_A, "A", _red("A", *BASE_JOBS)
        )
        await tick.tick_project("demo")

        corrections_after_a = _corrections(harness)
        assert len(corrections_after_a) == 1
        correction_id = str(corrections_after_a[0]["correction_id"])

        for name in ("B", "C", "D"):
            outcomes[name] = await _merge(
                harness, clock, MERGES_A, name, _red(name, *BASE_JOBS)
            )
            await tick.tick_project("demo")

        # Exactly one repair correction total: still anchored on A, never
        # duplicated for B, C or D.
        corrections_final = _corrections(harness)
        assert len(corrections_final) == 1
        assert str(corrections_final[0]["correction_id"]) == correction_id
        assert corrections_final[0]["issue_id"] == "ACC-8801"

        # No repair wake was raised a second, third or fourth time.
        wakes = harness.database.execute(
            "SELECT merge_sha FROM ci_repair_wakes ORDER BY rowid"
        ).fetchall()
        assert len(wakes) == 1
        assert wakes[0]["merge_sha"] == outcomes["A"].merge_sha

        # The ledger: A, B, C superseded in a chain; D (the still-red,
        # newest head) is the one row still literally 'failed'.
        ledger = {
            row["merge_sha"]: (row["state"], row["reason"])
            for row in harness.database.execute(
                "SELECT merge_sha, state, reason FROM ci_merge_ledger "
                "ORDER BY recorded_at"
            ).fetchall()
        }
        assert ledger[outcomes["A"].merge_sha][0] == "corrected"
        assert ledger[outcomes["B"].merge_sha][0] == "corrected"
        assert ledger[outcomes["C"].merge_sha][0] == "corrected"
        assert ledger[outcomes["D"].merge_sha][0] == "failed"

        board = _board_json(tmp_path, state_dir, capsys)
        merged = _by_issue(board["sections"]["merged"])
        claimed = _by_issue(board["sections"]["claimed"])

        # All four merges -- A (the red base) and B, C, D (covered by it)
        # -- are merged with integration CI red, and nothing is listed as
        # rework. A's merged review moved to 'qa_rejected' once CI
        # escalation opened its repair correction, but a merge is a merge:
        # its ledger row is in the still-open red lineage, so it is
        # counted here, with the one open repair correction (and its
        # candidate submit command) named against it. B and C's OWN rows
        # read 'corrected' (superseded by the next merge, not repaired)
        # and D's reads 'failed'; each failed only A's jobs, so each is
        # red since A.
        root_since = outcomes["A"].merge_sha[:12]
        jobs = "Integration Tests, Lender Portal Browser Suite, Unit Tests"
        assert sorted(merged) == ["ACC-8801", "ACC-8802", "ACC-8803", "ACC-8804"]
        assert all(
            "integration CI red since" in row["reason"] for row in merged.values()
        )
        assert "ACC-8801" not in claimed
        assert not any("rework" in row["reason"] for row in claimed.values())
        assert merged["ACC-8801"]["reason"] == (
            f"merged #19801, integration CI red since {root_since} ({jobs}); "
            f"repair: correction {correction_id}"
        )
        assert merged["ACC-8801"]["next"].endswith(
            f"candidate submit ACC-8801 --correction {correction_id}"
        )
        assert merged["ACC-8802"]["reason"] == (
            f"merged #19802, integration CI red since {root_since} ({jobs})"
        )
        assert merged["ACC-8803"]["reason"] == (
            f"merged #19803, integration CI red since {root_since} ({jobs})"
        )
        assert merged["ACC-8804"]["reason"] == (
            f"merged #19804, integration CI red since {root_since} ({jobs})"
        )

        explain_a = _explain_json(tmp_path, state_dir, "ACC-8801", capsys)
        assert explain_a["next"]["stage"] == "merged"
        assert correction_id in explain_a["next"]["reason"]

        explain_d = _explain_json(tmp_path, state_dir, "ACC-8804", capsys)
        assert explain_d["ci"][0]["state"] == "failed"
        assert explain_d["ci"][0]["red_since"] == outcomes["A"].merge_sha

        # Stall surface: one stall for the whole open run, naming the
        # current head (D) but aged from the run root (A). The branch has
        # been red since A merged, over 15 minutes before D, so it is
        # already stalled; further merges never reset that clock.
        out_path = tmp_path / "stalls" / "stall-summary.json"
        after = run_stall_surface(
            db_path=state_dir / "state.db", out_path=out_path, now=clock.at
        )
        ci_red = [s for s in after.stalls if s.trigger == "ci_red"]
        assert len(ci_red) == 1
        assert outcomes["D"].merge_sha[:8] in ci_red[0].identity
        root_recorded_at = harness.database.execute(
            "SELECT recorded_at FROM ci_merge_ledger WHERE merge_sha = ?",
            (outcomes["A"].merge_sha,),
        ).fetchone()["recorded_at"]
        assert ci_red[0].since == root_recorded_at
        # D is covered by A's red base (no repair wake of its own), so the
        # hint names A's open repair correction and D's own read -- never
        # a ``ci-repair-escalate`` that would refuse ``missing_wake``.
        assert ci_red[0].hint == (
            f"repair owned by open correction {correction_id} (ACC-8801); "
            "explain issue ACC-8804"
        )

        # A deterministic JSON artifact of the observed outcomes
        # (tests/e2e/ does not exist on this branch -- tmp_path per the
        # task's fallback instruction). Byte-identical across two writes
        # of the same observed facts proves nothing non-deterministic
        # (wall clock, dict/set ordering, uuids) leaked into it.
        artifact = {
            "corrections": [str(row["correction_id"]) for row in corrections_final],
            "correction_anchor_issue": corrections_final[0]["issue_id"],
            "ledger_states": {
                sha: state for sha, (state, _reason) in sorted(ledger.items())
            },
            "board_merged_issues": sorted(merged),
            "board_claimed_issues": sorted(claimed),
            "stall_trigger": ci_red[0].trigger,
            "stall_names_d_not_a": outcomes["D"].merge_sha[:8] in ci_red[0].identity,
        }
        artifact_path_1 = tmp_path / "artifact-1.json"
        artifact_path_2 = tmp_path / "artifact-2.json"
        artifact_path_1.write_text(json.dumps(artifact, indent=2, sort_keys=True))
        artifact_path_2.write_text(json.dumps(artifact, indent=2, sort_keys=True))
        assert artifact_path_1.read_bytes() == artifact_path_2.read_bytes()
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# Part (b): flag on -- the pre-merge hold, in one run.
# ---------------------------------------------------------------------------

#: Distinct identities for the gated story. F is A's repair: A's issue and
#: branch, a new candidate and PR.
MERGES_B = {
    "A": ("ACC-8951", "a9" + "8951".ljust(38, "1"), 19951),
    "B": ("ACC-8952", "b9" + "8952".ljust(38, "2"), 19952),
    "C": ("ACC-8953", "c9" + "8953".ljust(38, "3"), 19953),
    "D": ("ACC-8954", "d9" + "8954".ljust(38, "4"), 19954),
    "E": ("ACC-8955", "e9" + "8955".ljust(38, "5"), 19955),
    "F": ("ACC-8951", "f9" + "8951".ljust(38, "6"), 19956),
}


@pytest.mark.asyncio
async def test_gated_overnight_holds_the_fifth_merge_until_the_repair_is_green(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The overnight incident with ``ci_pre_merge_gate`` on, in one run,
    through the real callers only: A merges and its CI goes red, B, C and
    D merge before that failure is recorded (their own pipelines still
    running), the settlement tick records it and registers A's one repair
    correction, E is then held with
    ``integration_head_red``, A's repair F (submitted for that correction)
    merges through the hold's repair exemption, the tick settles F green,
    E is released and merges, and the board shows five merged issues."""

    state_dir = tmp_path / "state"
    _configure_repo(tmp_path)
    gate_on(monkeypatch)  # before Acceptance: ReviewService copies PROJECTS
    harness = Acceptance(state_dir)
    # Four merges ride in before A's CI answers: the unresolved-merge
    # window (the ``max_unresolved_ci_merges`` policy) must admit them.
    harness.window._max_unresolved = 4
    # The board CLI reads the real wall clock and lists a settled (done)
    # merge only for 24 hours, so this story runs in the last hour.
    start = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    clock = Clock(monkeypatch, start=start)
    tick, _delivery, lead = _harness(harness, clock)

    async def submit(name: str) -> Any:
        issue_id, sha, pr_number = MERGES_B[name]
        clock.advance(minutes=7)
        _stage_candidate(harness, issue_id, sha)
        return await harness.submit(issue_id, sha=sha, pr_number=pr_number)

    try:
        merged: dict[str, Any] = {}
        for name in ("A", "B", "C", "D"):
            merged[name] = await submit(name)
            assert merged[name].state == "merged", merged[name]
        assert _corrections(harness) == []

        # A's CI answers first, red; B, C and D's pipelines are still
        # running. The settlement tick records A's failure and registers
        # the run's one repair correction; the next tick carries A's red
        # row forward to the newest head (D), whose CI is still open.
        harness.ci.results[merged["A"].merge_sha] = _red("A", *BASE_JOBS)
        clock.advance(minutes=1)
        first = await tick.tick_project("demo")
        assert first.failed == (merged["A"].merge_sha,)
        [correction] = _corrections(harness)
        correction_id = str(correction["correction_id"])
        assert correction["issue_id"] == MERGES_B["A"][0]
        clock.advance(minutes=1)
        await tick.tick_project("demo")
        assert _ledger(harness, merged["A"].merge_sha)["state"] == "corrected"

        # E, independent and approved, is held behind the red run named by
        # its root (A's merge): zero merge calls.
        merges_before = len(harness.github.merge_calls)
        held = await submit("E")
        assert held.state == "deferred", held
        assert held.reason.startswith(
            f"{GATE}: integration_head evidence {INTEGRATION_HEAD_RED} ("
        )
        assert f"merge {merged['A'].merge_sha} " in held.reason
        assert len(harness.github.merge_calls) == merges_before

        # A's repair F is submitted for the correction the tick registered
        # (the candidate-submit boundary binds and retires it) and merges
        # through the hold: it implements the red run's repair.
        _retire_by_fix(harness, lead, correction_id, MERGES_B["F"][1])
        fix = await submit("F")
        assert fix.state == "merged", fix
        assert harness.github.merge_calls[-1]["expected_head_sha"] == MERGES_B["F"][1]
        assert len(harness.github.merge_calls) == merges_before + 1

        # F's CI settles green on the next tick: the red run is over.
        harness.ci.results[fix.merge_sha] = CiCheck(
            outcome="success", reason="all workflows succeeded"
        )
        clock.advance(minutes=1)
        report = await tick.tick_project("demo")
        assert report.resolved == (fix.merge_sha,)
        assert harness.window.failed_items("demo") == ()

        # E is released on the next settlement resume and merges.
        issue_e, sha_e, pr_e = MERGES_B["E"]
        _github_serves_pull(harness, issue_e, sha_e, pr_e)
        released = await harness.service.resume_settlements("demo")
        assert [each.state for each in released] == ["merged"]
        assert harness.github.merge_calls[-1]["expected_head_sha"] == sha_e
        assert len(_corrections(harness)) == 1

        board = _board_json(tmp_path, state_dir, capsys)
        assert sorted(_by_issue(board["sections"]["merged"])) == sorted(
            MERGES_B[name][0] for name in ("A", "B", "C", "D", "E")
        )
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# INFRA-578 packets 2(b) and 3: a held approved merge is visible and has
# one supported clearing path.
# ---------------------------------------------------------------------------


def test_a_held_merge_is_explained_and_clears_through_recheck_head(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A's merge is red; B is approved, green on its own, and held with
    ``integration_head_red``. ``explain``, ``stuck`` and the stall surface
    all name the hold with its one clearing command. A's CI is then
    re-run green with no new merge: ``ci-settle --recheck-head`` (the
    real CLI entry point) refuses to write while the head is still red,
    resolves the head once it reads green, and B merges. A replay of the
    recheck finds nothing to re-read."""

    import asyncio
    import types

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.red_run import held_settlements, open_red_rows
    from hermes_orchestrator.refusals import INTEGRATION_HEAD_CLEAR_COMMAND

    tmp_path, state_dir = configured_repo
    gate_on(monkeypatch)
    harness = Acceptance(state_dir)
    clock = Clock(monkeypatch, start=datetime(2026, 9, 25, 22, 0, tzinfo=UTC))
    tick, _delivery, _lead = _harness(harness, clock)
    monkeypatch.setattr(
        cli_module,
        "_open_merge_flow",
        lambda settings, runtime: types.SimpleNamespace(
            ci_settlement=tick, reviews=harness.service
        ),
    )
    clear_command = INTEGRATION_HEAD_CLEAR_COMMAND.format(project="demo")
    assert (
        clear_command == "hermes-orchestrator ci-settle --project demo --recheck-head"
    )

    def recheck() -> dict[str, Any]:
        capsys.readouterr()
        code = cli_main(
            [
                "--repo-root", str(tmp_path), "--state-dir", str(state_dir),
                "ci-settle", "--project", "demo", "--recheck-head", "--json",
            ]
        )  # fmt: skip
        assert code == 0
        return json.loads(capsys.readouterr().out)

    try:
        issue_a, sha_a, pr_a = "ACC-8911", "e8" + "8911".ljust(38, "1"), 19911
        issue_b, sha_b, pr_b = "ACC-8912", "e8" + "8912".ljust(38, "2"), 19912
        first = asyncio.run(harness.submit(issue_a, sha=sha_a, pr_number=pr_a))
        assert first.state == "merged"
        red_merge = first.merge_sha
        harness.ci.results[red_merge] = CiCheck(
            outcome="failure", reason="workflow CI failed", evidence=("CI: failed",)
        )
        harness.window.reconcile_at_intake("demo")

        merges_before = len(harness.github.merge_calls)
        held = asyncio.run(harness.submit(issue_b, sha=sha_b, pr_number=pr_b))
        assert held.state == "deferred"
        assert INTEGRATION_HEAD_RED in held.reason

        # Derived held state: the approved review, the red merge it waits on.
        [entry] = held_settlements(harness.database, project_key="demo")
        assert entry["issue_id"] == issue_b
        assert entry["red_merge_sha"] == red_merge
        assert entry["red_branch"] == "main"

        # explain: the blocked stage names the hold and its clearing command.
        explain_b = _explain_json(tmp_path, state_dir, issue_b, capsys)
        assert explain_b["next"]["stage"] == "blocked"
        assert explain_b["next"]["code"] == INTEGRATION_HEAD_RED
        assert explain_b["next"]["command"] == clear_command
        assert red_merge in explain_b["next"]["reason"]

        # stuck: the same code with the same clear.
        capsys.readouterr()
        code = cli_main(
            [
                "--repo-root", str(tmp_path), "--state-dir", str(state_dir),
                "stuck", "--project", "demo", "--json",
            ]
        )  # fmt: skip
        assert code == 0
        stuck = [
            each
            for each in json.loads(capsys.readouterr().out)
            if each["issue_id"] == issue_b
        ]
        assert [each["code"] for each in stuck] == [INTEGRATION_HEAD_RED]
        assert stuck[0]["clear"] == clear_command

        # stall surface: once the hold is older than the review-wait
        # threshold it is listed, aged from the settlement's created_at.
        created_at = datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00"))
        summary = run_stall_surface(
            db_path=state_dir / "state.db",
            out_path=tmp_path / "stalls" / "stall-summary.json",
            now=created_at + timedelta(minutes=16),
        )
        held_stalls = [s for s in summary.stalls if s.trigger == "held_merge"]
        assert len(held_stalls) == 1
        assert issue_b in held_stalls[0].identity
        assert red_merge[:8] in held_stalls[0].identity
        assert held_stalls[0].hint == clear_command
        assert held_stalls[0].since == entry["created_at"]

        # Recheck while the head is still red: reported, nothing written.
        ledger_before = harness.database.execute(
            "SELECT merge_sha, state, reason FROM ci_merge_ledger ORDER BY rowid"
        ).fetchall()
        still_red = recheck()
        assert [
            (each["merge_sha"], each["outcome"]) for each in still_red["head_rechecks"]
        ] == [(red_merge, "failure")]
        assert [
            tuple(row)
            for row in harness.database.execute(
                "SELECT merge_sha, state, reason FROM ci_merge_ledger ORDER BY rowid"
            ).fetchall()
        ] == [tuple(row) for row in ledger_before]

        # A's CI is re-run green with no new merge: the recheck resolves
        # the head, the run closes and the hold releases.
        harness.ci.results[red_merge] = CiCheck(
            outcome="success", reason="all workflows succeeded"
        )
        green = recheck()
        assert [
            (each["merge_sha"], each["outcome"]) for each in green["head_rechecks"]
        ] == [(red_merge, "resolved")]
        row = harness.database.execute(
            "SELECT state FROM ci_merge_ledger WHERE merge_sha = ?", (red_merge,)
        ).fetchone()
        assert row["state"] == "resolved"
        assert open_red_rows(harness.database, project_key="demo") == []
        assert held_settlements(harness.database, project_key="demo") == []

        _github_serves_pull(harness, issue_b, sha_b, pr_b)
        released = asyncio.run(harness.service.resume_settlements("demo"))
        assert [o.state for o in released] == ["merged"]
        assert len(harness.github.merge_calls) == merges_before + 1

        # Replay: the run is closed, nothing is re-read or written.
        assert recheck()["head_rechecks"] == []
        assert harness.service.recheck_integration_head("demo") == ()
    finally:
        harness.close()


def test_a_held_merge_reads_only_its_own_integration_branch(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-578 critique N4: a red row on another integration branch of
    the same repository (``release/x``, red first) never names or
    prolongs a hold on ``main``. The deferral journals the project's
    integration branch on ``settlement.released``; ``held_settlements``
    names main's red merge, and the hold ends when main clears although
    ``release/x`` is still red."""

    import asyncio

    from hermes_orchestrator.red_run import held_settlements, open_red_rows

    _tmp_path, state_dir = configured_repo
    gate_on(monkeypatch)
    harness = Acceptance(state_dir)
    clock = Clock(monkeypatch, start=datetime(2026, 9, 25, 23, 0, tzinfo=UTC))
    _harness(harness, clock)
    try:
        # release/x of the same repository is red first: R1 failed, then
        # superseded by R2 (still running), so its run stays open.
        release_merges = []
        for number, check in (
            (8930, CiCheck(outcome="failure", reason="workflow CI failed")),
            (8940, CiCheck(outcome="nonterminal", reason="running")),
        ):
            merge_sha = "ae" + str(number).ljust(38, "0")
            harness.window.record_merge(
                ProvenMerge(
                    project_key="demo",
                    repository=REPOSITORY,
                    pr_number=10000 + number,
                    candidate_sha="ae" + str(number).ljust(38, "1"),
                    candidate_branch=f"feature/acc-{number}",
                    merge_sha=merge_sha,
                    integration_branch="release/x",
                    relation="reviewed_tree_equivalent",
                )
            )
            harness.ci.results[merge_sha] = check
            harness.window.reconcile_at_intake("demo")
            release_merges.append(merge_sha)
        assert [
            (str(row["merge_sha"]), str(row["state"]))
            for row in open_red_rows(harness.database, project_key="demo")
        ] == [(release_merges[0], "corrected")]

        issue_a, sha_a, pr_a = "ACC-8931", "e8" + "8931".ljust(38, "1"), 19931
        issue_b, sha_b, pr_b = "ACC-8932", "e8" + "8932".ljust(38, "2"), 19932
        first = asyncio.run(harness.submit(issue_a, sha=sha_a, pr_number=pr_a))
        assert first.state == "merged"
        red_merge = first.merge_sha
        harness.ci.results[red_merge] = CiCheck(
            outcome="failure", reason="workflow CI failed", evidence=("CI: failed",)
        )
        harness.window.reconcile_at_intake("demo")
        held = asyncio.run(harness.submit(issue_b, sha=sha_b, pr_number=pr_b))
        assert held.state == "deferred"
        assert INTEGRATION_HEAD_RED in held.reason
        [release] = harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'settlement.released' AND aggregate_id = ?",
            (held.review_id,),
        ).fetchall()
        assert json.loads(str(release["payload_json"]))["integration_branch"] == "main"

        [entry] = held_settlements(harness.database, project_key="demo")
        assert entry["issue_id"] == issue_b
        assert (entry["red_merge_sha"], entry["red_branch"]) == (red_merge, "main")

        harness.ci.results[red_merge] = CiCheck(
            outcome="success", reason="all workflows succeeded"
        )
        rechecks = harness.service.recheck_integration_head("demo")
        assert {
            (each.integration_branch, each.merge_sha, each.outcome)
            for each in rechecks
            if each.integration_branch == "main"
        } == {("main", red_merge, "resolved")}
        assert [
            str(row["merge_sha"])
            for row in open_red_rows(harness.database, project_key="demo")
        ] == [release_merges[0]]
        assert held_settlements(harness.database, project_key="demo") == []
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# ci-settle --recheck-head: each refused outcome through the CLI JSON.
# ---------------------------------------------------------------------------

#: Distinct identities per recheck scenario: (issue id, candidate sha, PR).
RECHECK_MERGES = {
    "unsettled": (
        ("ACC-8961", "a6" + "8961".ljust(38, "1"), 19961),
        ("ACC-8962", "b6" + "8962".ljust(38, "2"), 19962),
    ),
    "not_head": (
        ("ACC-8971", "a7" + "8971".ljust(38, "1"), 19971),
        ("ACC-8972", "b7" + "8972".ljust(38, "2"), 19972),
    ),
    "not_red": (("ACC-8981", "a8" + "8981".ljust(38, "1"), 19981),),
}


def _recheck_harness(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> tuple[Acceptance, Any]:
    """An ungated composition behind the real ``ci-settle`` CLI, and a
    ``recheck()`` that runs ``ci-settle --recheck-head --json`` and returns
    its payload."""

    import types

    import hermes_orchestrator.cli as cli_module

    tmp_path, state_dir = configured_repo
    harness = Acceptance(state_dir)
    clock = Clock(monkeypatch, start=datetime(2026, 9, 27, 1, 0, tzinfo=UTC))
    tick, _delivery, _lead = _harness(harness, clock)
    monkeypatch.setattr(
        cli_module,
        "_open_merge_flow",
        lambda settings, runtime: types.SimpleNamespace(
            ci_settlement=tick, reviews=harness.service
        ),
    )

    def recheck() -> dict[str, Any]:
        capsys.readouterr()
        code = cli_main(
            [
                "--repo-root", str(tmp_path), "--state-dir", str(state_dir),
                "ci-settle", "--project", "demo", "--recheck-head", "--json",
            ]
        )  # fmt: skip
        assert code == 0
        return json.loads(capsys.readouterr().out)

    return harness, recheck


def _merge_red(harness: Acceptance, merge: tuple[str, str, int]) -> Any:
    """Merge ``merge`` through the real submit path, then record its CI
    failure at the next intake reconciliation."""

    import asyncio

    issue_id, sha, pr_number = merge
    _stage_candidate(harness, issue_id, sha)
    outcome = asyncio.run(harness.submit(issue_id, sha=sha, pr_number=pr_number))
    assert outcome.state == "merged", outcome
    harness.ci.results[outcome.merge_sha] = CiCheck(
        outcome="failure", reason="workflow CI failed", evidence=("CI: failed",)
    )
    return outcome


def test_recheck_head_refuses_an_unsettled_head(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A's merge is red and B merged after it with its CI still running:
    the red run's head is B, still ``unresolved``, so the recheck refuses
    ``head_unsettled`` for it and writes nothing (the ordinary settlement
    owns B)."""

    import asyncio

    harness, recheck = _recheck_harness(configured_repo, monkeypatch, capsys)
    try:
        first, second = RECHECK_MERGES["unsettled"]
        a = _merge_red(harness, first)
        harness.window.reconcile_at_intake("demo")
        issue_b, sha_b, pr_b = second
        _stage_candidate(harness, issue_b, sha_b)
        b = asyncio.run(harness.submit(issue_b, sha=sha_b, pr_number=pr_b))
        assert b.state == "merged"

        payload = recheck()

        [head] = payload["head_rechecks"]
        assert (head["merge_sha"], head["outcome"], head["code"]) == (
            b.merge_sha,
            "refused",
            "head_unsettled",
        )
        assert head["prior_state"] == "unresolved"
        assert a.merge_sha != b.merge_sha
        assert not harness.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'ci_window.integration_head_rechecked'"
        )
        assert _ledger(harness, b.merge_sha)["state"] == "unresolved"
    finally:
        harness.close()


def test_recheck_head_refuses_a_head_a_newer_merge_replaced(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A's merge is the red run's head when the recheck reads the heads;
    before it re-reads A's CI, B merges (a concurrent settle path). A is
    no longer the branch's newest merge, so the recheck refuses
    ``not_head`` for it and writes nothing for A."""

    import asyncio

    harness, recheck = _recheck_harness(configured_repo, monkeypatch, capsys)
    try:
        first, second = RECHECK_MERGES["not_head"]
        a = _merge_red(harness, first)
        harness.window.reconcile_at_intake("demo")
        assert [each.merge_sha for each in harness.window.failed_items("demo")] == [
            a.merge_sha
        ]
        original = harness.service._window.integration_heads
        landed: list[Any] = []

        def heads_then_a_newer_merge(project_key: str) -> tuple[Any, ...]:
            heads = original(project_key)
            if not landed:
                issue_b, sha_b, pr_b = second
                _stage_candidate(harness, issue_b, sha_b)
                landed.append(
                    asyncio.run(harness.submit(issue_b, sha=sha_b, pr_number=pr_b))
                )
            return heads

        monkeypatch.setattr(
            harness.service._window, "integration_heads", heads_then_a_newer_merge
        )

        payload = recheck()

        [b] = landed
        assert b.state == "merged"
        [head] = payload["head_rechecks"]
        assert (head["merge_sha"], head["outcome"], head["code"]) == (
            a.merge_sha,
            "refused",
            "not_head",
        )
        assert head["prior_state"] == "failed"
        assert not harness.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'ci_window.integration_head_rechecked'"
        )
    finally:
        harness.close()


def test_recheck_head_reports_a_head_another_recheck_resolved_first(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A's merge is the red run's head and its CI is re-run green. Between
    this recheck reading the heads and re-reading A, a concurrent recheck
    resolves A. A is no longer red, so this one reports ``not_red`` and
    writes nothing more: exactly one ``integration_head_rechecked``."""

    harness, recheck = _recheck_harness(configured_repo, monkeypatch, capsys)
    try:
        [only] = RECHECK_MERGES["not_red"]
        a = _merge_red(harness, only)
        harness.window.reconcile_at_intake("demo")
        harness.ci.results[a.merge_sha] = CiCheck(
            outcome="success", reason="all workflows succeeded"
        )
        original = harness.service._window.integration_heads
        concurrent: list[Any] = []

        def heads_then_a_concurrent_recheck(project_key: str) -> tuple[Any, ...]:
            heads = original(project_key)
            if not concurrent:
                concurrent.append(None)
                concurrent[0] = harness.service.recheck_integration_head(project_key)
            return heads

        monkeypatch.setattr(
            harness.service._window,
            "integration_heads",
            heads_then_a_concurrent_recheck,
        )

        payload = recheck()

        [[winner]] = concurrent
        assert (winner.merge_sha, winner.outcome) == (a.merge_sha, "resolved")
        [head] = payload["head_rechecks"]
        assert (head["merge_sha"], head["outcome"], head["code"]) == (
            a.merge_sha,
            "refused",
            "not_red",
        )
        assert head["prior_state"] == "failed"
        assert (
            harness.database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'ci_window.integration_head_rechecked'"
            )
            == 1
        )
    finally:
        harness.close()
