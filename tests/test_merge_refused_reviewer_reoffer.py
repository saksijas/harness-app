"""INFRA-497: a ``merge_refused`` park whose approving Reviewer was
replaced is routed to the CURRENT Reviewer, through the real CLI.

``merge-settle --review`` refuses that park
(``merge_refused_reviewer_replaced``) because a merge is only ever sent
under the Reviewer that approved it. Before INFRA-497 nothing told the
new Reviewer: the park had already completed the wake, so INFRA-397's
admitted-wake re-offer never fired, and the new Reviewer's approval was
refused as a conflicting verdict. Now the seat daemon tick (and the
refusal itself) re-offers the parked candidate through the same
``redispatch_review_wake`` packet (once per channel generation), the new
Reviewer's normal ``submit-review`` rebinds the park (approved) or
returns it to the Builder (corrections_required), and the same
``merge-settle --review`` retries the merge.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.github import (
    MergeEffectJournal,
    MergeOutcomePending,
    MergeRefused,
)
from tests.integration.test_fable_ready_acceptance import SHA_A, SHA_B
from tests.seat_review_flow import SeatShapedFlow
from tests.test_reviewer_seat_flip import (
    PROJECT,
    REVIEWER_SESSION,
    REVIEWER_SESSION_2,
    SEAT_CELL,
    _candidate_ready,
    _changed,
    _channel,
    _cli,
    _event_types,
    _everything,
    _json,
    _last_sequence,
    _lease,
    _packets,
    _register,
    _seat,
    _tick,
    _wake,
)
from tests.test_reviewer_seat_flip import _codex_is_gone as _codex_is_gone
from tests.test_reviewer_seat_flip import flow as flow
from tests.test_reviewer_seat_flip import repo as repo
from tests.test_reviewer_seat_flip import settings as settings


def _park(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    deferred: bool = False,
) -> tuple[str, str]:
    """Reviewer generation 6 approves ENG-10; GitHub refuses the merge
    (404), so the review parks ``merge_refused``. Returns (event, review).
    ``deferred``: the turn's merge outcome is pending (stored ``deferred``)
    and the refusal parks it later, in ``merge-settle --review``."""

    import hermes_orchestrator.cli as cli_module

    _lease(flow.database, "ENG-10")
    ready = _candidate_ready(repo, flow, monkeypatch, "ENG-10", SHA_A, 15)
    assert ready.exit_code == 0, ready.output
    event_id = str(_json(ready)["event_id"])
    assert _register(repo).exit_code == 0
    assert _seat(repo, "rotate").exit_code == 0
    asyncio.run(_tick(flow))
    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION, "--json")
    )
    fetched = _cli(
        repo, "packet-fetch", "--session", REVIEWER_SESSION,
        "--packet", context["pending_packet"],
    )  # fmt: skip
    assert fetched.exit_code == 0, fetched.output
    asyncio.run(_tick(flow))
    verdict_path = tmp_path / "approved-6.json"
    verdict_path.write_text(flow.verdict(SHA_A, "feature/eng-10", 15), encoding="utf-8")
    composed = flow.flow()
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda *_args: composed)
    flow.github.merge_error = MergeRefused("Not Found", status=404)
    if deferred:
        flow.github.merge_error = MergeOutcomePending("5xx", retry_after=None)
    parked = _submit(repo, event_id, verdict_path, generation=6)
    assert parked.exit_code == 0, parked.output
    if deferred:
        assert _json(parked)["merger_turn"] == "deferred"
        flow.github.merge_error = MergeRefused("Not Found", status=404)
        review = str(flow.database.scalar(
            "SELECT review_id FROM reviews WHERE event_id = ?", (event_id,)
        ))
        _merge_settle(repo, review)
    review = flow.database.execute(
        "SELECT review_id, state, reason FROM reviews WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert str(review["state"]) == "blocked"
    assert str(review["reason"]).startswith("merge_refused:")
    assert _wake(flow.database, event_id)["state"] == "completed"
    return event_id, str(review["review_id"])


def _submit(
    repo: tuple[Path, Path], event_id: str, verdict: Path, *, generation: int
) -> Any:
    return _cli(
        repo, "submit-review", "--project", PROJECT, "--issue", "ENG-10",
        "--event", event_id, "--candidate-sha", SHA_A, "--thread", SEAT_CELL,
        "--generation", str(generation), "--verdict", str(verdict),
    )  # fmt: skip


def _merge_settle(repo: tuple[Path, Path], review_id: str) -> Any:
    return _cli(
        repo, "merge-settle", "--project", PROJECT, "--review", review_id,
        "--json",
    )  # fmt: skip


def _replace_reviewer(repo: tuple[Path, Path], flow: SeatShapedFlow) -> None:
    swapped = _register(
        repo, session=REVIEWER_SESSION_2, extra=("--expected-generation", "1")
    )
    assert swapped.exit_code == 0, swapped.output
    rotated = _seat(repo, "rotate", session=REVIEWER_SESSION_2, generation=2)
    assert rotated.exit_code == 0, rotated.output
    assert _channel(flow.database)[1] == 7


def _review_state(flow: SeatShapedFlow, review_id: str) -> str:
    return str(
        flow.database.scalar(
            "SELECT state FROM reviews WHERE review_id = ?", (review_id,)
        )
    )


def _reoffered_packet(
    repo: tuple[Path, Path], review_id: str, event_id: str
) -> str:
    """The new Reviewer's own read of its re-offer packet; asserts the
    park notice travels in it and returns the fetched body."""

    context = _json(
        _cli(repo, "review-context", "--session", REVIEWER_SESSION_2, "--json")
    )
    packet_id = context["pending_packet"]
    assert packet_id is not None
    fetched = _cli(
        repo, "packet-fetch", "--session", REVIEWER_SESSION_2, "--packet", packet_id
    )
    assert fetched.exit_code == 0, fetched.output
    body = str(fetched.stdout)
    assert "re-review" in body.lower()
    assert f"event={event_id}" in body
    assert "generation=7" in body
    assert SHA_A in body
    assert "GitHub refused the merge" in body
    assert "merge_refused:404" in body
    assert f"merge-settle --project {PROJECT} --review {review_id}" in body
    return body


def _approve_and_merge(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    tmp_path: Path,
    event_id: str,
    review_id: str,
    merges_before: int,
) -> None:
    """The retired generation cannot re-approve; the new one rebinds the
    park (naming ``merge-settle``), replays as a no-op, and the named
    clearing command merges once the cause is fixed."""

    stale_path = tmp_path / "approved-6-again.json"
    stale_path.write_text(flow.verdict(SHA_A, "feature/eng-10", 15), encoding="utf-8")
    stale_before = _everything(flow.database)
    stale = _submit(repo, event_id, stale_path, generation=6)
    assert stale.exit_code == 1, stale.output
    assert "ready reviewer-channel binding" in stale.stderr
    assert _changed(stale_before, _everything(flow.database)) == set()

    approved = tmp_path / "approved-7.json"
    approved.write_text(flow.verdict(SHA_A, "feature/eng-10", 15), encoding="utf-8")
    reapproval_seq = _last_sequence(flow.database)
    result = _submit(repo, event_id, approved, generation=7)
    assert result.exit_code == 0, result.output
    assert f"merge-settle --project {PROJECT} --review {review_id}" in result.stdout
    assert "review.reapproved" in _event_types(flow.database, reapproval_seq)
    assert _review_state(flow, review_id) == "blocked"
    assert _settlement(flow, event_id) == (SEAT_CELL, 7, "failed")
    assert len(flow.github.merge_calls) == merges_before

    again_before = _everything(flow.database)
    again = _submit(repo, event_id, approved, generation=7)
    assert again.exit_code == 0, again.output
    assert again.stdout == result.stdout
    assert _changed(again_before, _everything(flow.database)) == set()

    flow.github.merge_error = None
    merged = _merge_settle(repo, review_id)
    assert merged.exit_code == 0, merged.output
    assert _review_state(flow, review_id) == "merged"
    assert len(flow.github.merge_calls) == merges_before + 1


def _settlement(flow: SeatShapedFlow, event_id: str) -> tuple[Any, ...]:
    return tuple(
        flow.database.execute(
            "SELECT thread_id, thread_generation, state FROM merge_settlements "
            "WHERE event_id = ?",
            (event_id,),
        ).fetchone()
    )


def test_the_daemon_tick_offers_a_replaced_reviewers_park_and_it_merges(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    merges_before = len(flow.github.merge_calls)
    _replace_reviewer(repo, flow)
    before = _everything(flow.database)
    sequence = _last_sequence(flow.database)

    # The seat daemon tick alone offers the park to the new Reviewer.
    asyncio.run(_tick(flow))

    assert _changed(before, _everything(flow.database)) == {
        "seat_packets",
        "channel_events",
        "events",
    }
    assert _event_types(flow.database, sequence) == ["wake_admission.requested"]
    assert _packets(flow.database)[-1] == (
        "published",
        SEAT_CELL,
        REVIEWER_SESSION_2,
    )
    assert _review_state(flow, review_id) == "blocked"

    # A second tick offers nothing more.
    quiet = _everything(flow.database)
    asyncio.run(_tick(flow))
    assert _changed(quiet, _everything(flow.database)) == set()

    # merge-settle still refuses the park, reports it offered, and writes
    # nothing.
    refused = _merge_settle(repo, review_id)
    assert refused.exit_code == 1, refused.output
    payload = _json(refused)
    assert "merge_refused_reviewer_replaced" in payload["error"]
    assert payload["reoffer"]["outcome"] == "already_offered"
    assert "submit-review" in payload["reoffer"]["clearing_command"]
    assert _changed(quiet, _everything(flow.database)) == set()

    _reoffered_packet(repo, review_id, event_id)
    _approve_and_merge(repo, flow, tmp_path, event_id, review_id, merges_before)


def test_merge_settle_offers_a_replaced_reviewers_park_and_it_merges(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    merges_before = len(flow.github.merge_calls)
    _replace_reviewer(repo, flow)
    before = _everything(flow.database)
    sequence = _last_sequence(flow.database)

    refused = _merge_settle(repo, review_id)

    assert refused.exit_code == 1, refused.output
    payload = _json(refused)
    assert "merge_refused_reviewer_replaced" in payload["error"]
    reoffer = payload["reoffer"]
    assert reoffer["outcome"] == "reoffered"
    assert (reoffer["thread_id"], reoffer["generation"]) == (SEAT_CELL, 7)
    assert reoffer["dispatch_key"]
    # Exactly one packet to the NEW session; the park itself is untouched.
    assert _changed(before, _everything(flow.database)) == {
        "seat_packets",
        "channel_events",
        "events",
    }
    assert _event_types(flow.database, sequence) == ["wake_admission.requested"]
    assert _packets(flow.database)[-1] == (
        "published",
        SEAT_CELL,
        REVIEWER_SESSION_2,
    )
    assert _review_state(flow, review_id) == "blocked"

    # Replay of the same park, and the daemon tick after it: zero writes.
    replay_before = _everything(flow.database)
    replayed = _merge_settle(repo, review_id)
    assert replayed.exit_code == 1, replayed.output
    assert _json(replayed)["reoffer"]["outcome"] == "already_offered"
    asyncio.run(_tick(flow))
    assert _changed(replay_before, _everything(flow.database)) == set()

    _reoffered_packet(repo, review_id, event_id)
    _approve_and_merge(repo, flow, tmp_path, event_id, review_id, merges_before)


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("rebound", [False, True])
def test_corrections_on_a_replaced_reviewers_park_return_it_to_the_builder(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    rebound: bool,
    deferred: bool,
) -> None:
    """I1: the new Reviewer's ``corrections_required`` on the park is the
    approved-unmerged rework transition from the park: the review is
    reopened for rework, the settlement revoked, the unlanded merge
    effect discarded, and the Builder gets the correction."""

    event_id, review_id = _park(
        repo, flow, monkeypatch, tmp_path, deferred=deferred
    )
    merges_before = len(flow.github.merge_calls)
    _replace_reviewer(repo, flow)
    asyncio.run(_tick(flow))
    if rebound:
        approved = tmp_path / "approved-7.json"
        approved.write_text(
            flow.verdict(SHA_A, "feature/eng-10", 15), encoding="utf-8"
        )
        assert _submit(repo, event_id, approved, generation=7).exit_code == 0
        assert _settlement(flow, event_id) == (SEAT_CELL, 7, "failed")
    corrections = tmp_path / "corrections-7.json"
    corrections.write_text(
        flow.verdict(SHA_A, "feature/eng-10", 15, defect=True), encoding="utf-8"
    )
    # The park's released (pending, unclaimed, unanswered) merge effect:
    # nothing will ever send it again once the review is reworked.
    _seed_merge_effect(flow, review_id, claim_token=None)
    before = _everything(flow.database)
    sequence = _last_sequence(flow.database)

    result = _submit(repo, event_id, corrections, generation=7)

    assert result.exit_code == 0, result.output
    assert _json(result)["merger_turn"] == "corrections_required"
    assert "merge_refused park" in _json(result)["reason"]
    assert _review_state(flow, review_id) == "corrections_required"
    settlement = flow.database.execute(
        "SELECT state, reason, owner_token FROM merge_settlements "
        "WHERE settlement_id = ?",
        (review_id,),
    ).fetchone()
    assert str(settlement["state"]) == "failed"
    assert str(settlement["reason"]).startswith("revoked_for_rework")
    assert settlement["owner_token"] is None
    assert _effects(flow, review_id) == 0
    types = _event_types(flow.database, sequence)
    assert "review.rework_reopened" in types
    assert "settlement.reopened" in types
    assert "settlement.revoked" in types
    assert "lead_corrections" in _changed(before, _everything(flow.database))
    assert len(flow.github.merge_calls) == merges_before

    # Replay: the stored outcome, nothing written.
    replay_before = _everything(flow.database)
    replayed = _submit(repo, event_id, corrections, generation=7)
    assert replayed.exit_code == 0, replayed.output
    assert replayed.stdout == result.stdout
    assert _changed(replay_before, _everything(flow.database)) == set()

    # The park is gone: the tick offers nothing (it only projects the
    # correction's external effects) and merge-settle never merges the
    # revoked approval.
    packets = _packets(flow.database)
    asyncio.run(_tick(flow))
    assert _changed(replay_before, _everything(flow.database)) <= {
        "external_effects"
    }
    assert _packets(flow.database) == packets
    flow.github.merge_error = None
    _merge_settle(repo, review_id)
    assert _review_state(flow, review_id) == "corrections_required"
    assert len(flow.github.merge_calls) == merges_before


def _effects(flow: SeatShapedFlow, review_id: str) -> int:
    return int(
        flow.database.scalar(
            "SELECT COUNT(*) FROM github_merge_effects WHERE effect_id = ?",
            (f"merge:{review_id}",),
        )
    )


def _seed_merge_effect(
    flow: SeatShapedFlow, review_id: str, *, claim_token: str | None
) -> None:
    """A ``merge:{review}`` journal row, with the journal wired into the
    review service the way ``build_merge_flow`` wires it (the seat
    fixture's fake GitHub journals nothing)."""

    flow.reviews._merge_journal = MergeEffectJournal(flow.database)
    flow.database.execute(
        "INSERT INTO github_merge_effects(effect_id, repository, pr_number, "
        "head_sha, head_ref, base_ref, merge_method, state, request_json, "
        "response_json, claim_token, claim_expires_at, created_at, updated_at) "
        "VALUES (?, 'acme/demo', 15, ?, 'feature/eng-10', 'main', 'squash', "
        "'pending', '{}', NULL, ?, NULL, ?, ?)",
        (
            f"merge:{review_id}",
            SHA_A,
            claim_token,
            "2026-08-28T12:00:00+00:00",
            "2026-08-28T12:00:00+00:00",
        ),
    )


def test_corrections_on_a_park_whose_merge_is_claimed_are_refused(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A park whose merge effect is claimed (a merge may be in flight)
    is never reworked: the submission is refused and nothing changes."""

    event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    _replace_reviewer(repo, flow)
    asyncio.run(_tick(flow))
    _seed_merge_effect(flow, review_id, claim_token="in-flight")
    corrections = tmp_path / "corrections-7.json"
    corrections.write_text(
        flow.verdict(SHA_A, "feature/eng-10", 15, defect=True), encoding="utf-8"
    )
    before = _everything(flow.database)

    refused = _submit(repo, event_id, corrections, generation=7)

    assert refused.exit_code == 1, refused.output
    assert _changed(before, _everything(flow.database)) == set()
    assert _review_state(flow, review_id) == "blocked"
    assert _effects(flow, review_id) == 1


def test_concurrent_identical_reapprovals_both_return_the_stored_outcome(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """M1: two connections submit the same re-approval. B reads the park's
    verdict row, then A (the real CLI on its OWN connection) commits the
    rebind; B's rebind finds nothing to move and returns A's stored
    outcome with nothing written."""

    import hermes_orchestrator.cli as cli_module

    own_connection = cli_module._open_merge_flow
    event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    _replace_reviewer(repo, flow)
    asyncio.run(_tick(flow))
    approved = tmp_path / "approved-7.json"
    approved.write_text(flow.verdict(SHA_A, "feature/eng-10", 15), encoding="utf-8")
    monkeypatch.setattr(cli_module, "_open_merge_flow", own_connection)
    turns = flow.turns
    read = turns._read_submission
    raced: dict[str, Any] = {}

    def read_then_lose_the_race(event: str) -> Any:
        stale = read(event)
        if "a" not in raced:

            def run_a() -> None:
                raced["a"] = _submit(repo, event_id, approved, generation=7)

            thread = threading.Thread(target=run_a)
            thread.start()
            thread.join()
            raced["after_a"] = _everything(flow.database)
        return stale

    monkeypatch.setattr(turns, "_read_submission", read_then_lose_the_race)

    outcome = asyncio.run(
        turns.submit_review(
            PROJECT,
            issue_id="ENG-10",
            event_id=event_id,
            candidate_sha=SHA_A,
            reviewed_thread_id=SEAT_CELL,
            reviewed_generation=7,
            verdict_json=approved.read_text(encoding="utf-8"),
        )
    )

    a = raced["a"]
    assert a.exit_code == 0, a.output
    assert f"merge-settle --project {PROJECT} --review {review_id}" in a.stdout
    assert outcome.kind == "blocked"
    assert outcome.reason == _json(a)["reason"]
    assert _changed(raced["after_a"], _everything(flow.database)) == set()
    assert _settlement(flow, event_id) == (SEAT_CELL, 7, "failed")


def _seed_provenance(
    flow: SeatShapedFlow, *, issue_id: str, candidate_sha: str
) -> None:
    """Copy ENG-10/SHA_A's provenance to another (issue, sha), so the
    submission gates pass and the park's own identity check is what
    refuses."""

    row = dict(
        flow.database.execute(
            "SELECT * FROM candidate_provenance WHERE project_key = ? "
            "AND issue_id = 'ENG-10' AND candidate_sha = ?",
            (PROJECT, SHA_A),
        ).fetchone()
    )
    row.update(issue_id=issue_id, candidate_sha=candidate_sha)
    columns = ", ".join(row)
    marks = ", ".join("?" for _ in row)
    flow.database.execute(
        f"INSERT INTO candidate_provenance ({columns}) VALUES ({marks})",
        tuple(row.values()),
    )


@pytest.mark.parametrize("wrong", ["candidate_sha", "issue"])
def test_a_reapproval_of_a_different_identity_is_refused_with_no_writes(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    wrong: str,
) -> None:
    event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    _replace_reviewer(repo, flow)
    asyncio.run(_tick(flow))
    issue_id, sha = (
        ("ENG-10", SHA_B) if wrong == "candidate_sha" else ("ENG-11", SHA_A)
    )
    _seed_provenance(flow, issue_id=issue_id, candidate_sha=sha)
    path = tmp_path / "wrong.json"
    path.write_text(flow.verdict(sha, "feature/eng-10", 15), encoding="utf-8")
    before = _everything(flow.database)

    refused = _cli(
        repo, "submit-review", "--project", PROJECT, "--issue", issue_id,
        "--event", event_id, "--candidate-sha", sha, "--thread", SEAT_CELL,
        "--generation", "7", "--verdict", str(path),
    )  # fmt: skip

    assert refused.exit_code == 1, refused.output
    assert "conflicting verdict submission" in refused.stderr
    assert _changed(before, _everything(flow.database)) == set()
    assert _settlement(flow, event_id) == (SEAT_CELL, 6, "failed")
    assert _review_state(flow, review_id) == "blocked"


def test_github_refusing_again_after_the_rebind_parks_and_then_recovers(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    merges_before = len(flow.github.merge_calls)
    _replace_reviewer(repo, flow)
    asyncio.run(_tick(flow))
    approved = tmp_path / "approved-7.json"
    approved.write_text(flow.verdict(SHA_A, "feature/eng-10", 15), encoding="utf-8")
    assert _submit(repo, event_id, approved, generation=7).exit_code == 0

    # GitHub still refuses: the rebound park is an ordinary park again,
    # under the Reviewer that is current -- no re-offer, no refusal.
    again = _merge_settle(repo, review_id)
    assert len(flow.github.merge_calls) == merges_before + 1
    assert "merge_refused_reviewer_replaced" not in again.output
    assert _review_state(flow, review_id) == "blocked"
    assert _settlement(flow, event_id) == (SEAT_CELL, 7, "failed")
    quiet = _everything(flow.database)
    asyncio.run(_tick(flow))
    assert _changed(quiet, _everything(flow.database)) == set()

    flow.github.merge_error = None
    merged = _merge_settle(repo, review_id)
    assert merged.exit_code == 0, merged.output
    assert _review_state(flow, review_id) == "merged"
    assert len(flow.github.merge_calls) == merges_before + 2


@pytest.mark.parametrize("gone", ["channel_not_ready", "seat_unbound"])
def test_with_no_current_reviewer_the_park_stays_and_names_its_clear(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    gone: str,
) -> None:
    _event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    _replace_reviewer(repo, flow)
    if gone == "channel_not_ready":
        flow.database.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' WHERE project_key = ?",
            (PROJECT,),
        )
    else:
        # The seat the channel names is gone: no active worker binding.
        flow.database.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
            "retired_reason = 'test' WHERE cell_id = ? AND state = 'active'",
            ("2026-08-28T12:00:00+00:00", SEAT_CELL),
        )
    before = _everything(flow.database)

    refused = _merge_settle(repo, review_id)

    assert refused.exit_code == 1, refused.output
    payload = _json(refused)
    assert "merge_refused_reviewer_replaced" in payload["error"]
    reoffer = payload["reoffer"]
    assert reoffer["outcome"] == "no_reviewer_binding"
    clear = reoffer["clearing_command"]
    assert f"start-lane --project {PROJECT} --lane review" in clear
    assert f"merge-settle --project {PROJECT} --review {review_id}" in clear
    assert _changed(before, _everything(flow.database)) == set()
    assert _review_state(flow, review_id) == "blocked"


def test_a_park_no_seat_can_be_offered_names_the_reviewers_own_submit(
    repo: tuple[Path, Path],
    flow: SeatShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """M4: when the project's delivery has no seat transport (what
    ``RoutedDelivery`` answers for a Codex App-Server project), nothing
    is offered and ``not_offerable`` names the current Reviewer's own
    ``submit-review`` followed by ``merge-settle``."""

    from hermes_orchestrator.claude_merger_delivery import (
        REDISPATCH_NO_SEAT_TRANSPORT,
        Redispatch,
    )

    event_id, review_id = _park(repo, flow, monkeypatch, tmp_path)
    _replace_reviewer(repo, flow)
    monkeypatch.setattr(
        flow.turns._delivery,
        "redispatch_review_wake",
        lambda *_a, **_k: Redispatch(reason=REDISPATCH_NO_SEAT_TRANSPORT),
    )
    before = _everything(flow.database)

    refused = _merge_settle(repo, review_id)

    assert refused.exit_code == 1, refused.output
    reoffer = _json(refused)["reoffer"]
    assert reoffer["outcome"] == "not_offerable"
    assert (reoffer["thread_id"], reoffer["generation"]) == (SEAT_CELL, 7)
    clear = reoffer["clearing_command"]
    assert (
        f"submit-review --project {PROJECT} --issue ENG-10 --event {event_id} "
        f"--candidate-sha {SHA_A} --thread {SEAT_CELL} --generation 7"
    ) in clear
    assert f"merge-settle --project {PROJECT} --review {review_id}" in clear
    assert _changed(before, _everything(flow.database)) == set()
