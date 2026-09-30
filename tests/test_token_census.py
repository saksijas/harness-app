"""Per-task cost telemetry for the daily census (INFRA-555).

Covers :mod:`hermes_orchestrator.token_census`: the weighted-cost turn
scanner, the cache-write-cause heuristic, the read-only merged-candidate
join against ``review.settled`` control-operation receipts, and the
end-to-end census that ties them together into the markdown file the
daily census writes to ``usage/token-latest.md``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.token_census import (
    CAUSE_LABELS,
    Turn,
    build_census,
    classify_cache_write,
    classify_seat,
    load_project_repo_names,
    merged_candidates_by_project,
    percentile,
    render_markdown,
    resolve_project,
    run_census,
)

NOW = datetime(2026, 9, 24, 12, 0, 0, tzinfo=UTC)


def _assistant_line(
    *,
    request_id: str,
    at: datetime,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cache_read: int = 0,
    cache_write_5m: int = 0,
    cache_write_1h: int = 0,
) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "requestId": request_id,
            "timestamp": at.isoformat().replace("+00:00", "Z"),
            "message": {
                "model": "claude",
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": cache_write_5m + cache_write_1h,
                    "cache_creation": {
                        "ephemeral_5m_input_tokens": cache_write_5m,
                        "ephemeral_1h_input_tokens": cache_write_1h,
                    },
                },
            },
        }
    )


def _write_transcript(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")


# --------------------------------------------------------------------
# percentile
# --------------------------------------------------------------------


def test_percentile_empty_series_is_zero() -> None:
    assert percentile([], 50) == 0.0


def test_percentile_single_value() -> None:
    assert percentile([42], 90) == 42.0


def test_percentile_matches_known_interpolation() -> None:
    data = [10, 20, 30, 40]
    # rank = (4-1) * 0.5 = 1.5 -> interpolate between index 1 (20) and 2 (30)
    assert percentile(data, 50) == 25.0
    assert percentile(data, 100) == 40.0
    assert percentile(data, 0) == 10.0


# --------------------------------------------------------------------
# classify_seat
# --------------------------------------------------------------------


def test_classify_seat_subagent_path_is_always_a_child() -> None:
    path = Path("/home/.claude-max-a/projects/proj/session/subagents/agent-xyz.jsonl")
    is_child, role = classify_seat(path, {"d1b20230": "coordinator"})
    assert is_child is True
    assert role == "child"


def test_classify_seat_matches_seat_map_prefix() -> None:
    path = Path("/home/.claude-max-a/projects/proj/d1b20230-session.jsonl")
    is_child, role = classify_seat(path, {"d1b20230": "coordinator"})
    assert is_child is False
    assert role == "coordinator"


def test_classify_seat_unmatched_is_other_session() -> None:
    path = Path("/home/.claude-max-a/projects/proj/deadbeef-session.jsonl")
    is_child, role = classify_seat(path, {"d1b20230": "coordinator"})
    assert is_child is False
    assert role == "other-session"


# --------------------------------------------------------------------
# classify_cache_write
# --------------------------------------------------------------------


def _turn(*, at: float, in_tok=0, cw5=0, cw1h=0, cr=0, out=0) -> Turn:
    return Turn(
        session_key=("max-a", "s"),
        at=at,
        in_tok=in_tok,
        cw5=cw5,
        cw1h=cw1h,
        cr=cr,
        out=out,
        is_child=False,
        seat_role="other-session",
    )


def test_classify_cache_write_no_write_is_none() -> None:
    turn = _turn(at=0.0, in_tok=100, cr=100)
    assert classify_cache_write(turn, None) is None


def test_classify_cache_write_first_turn_in_session_is_incremental() -> None:
    turn = _turn(at=0.0, in_tok=500, cw5=2000)
    assert classify_cache_write(turn, None) == "incremental"


def test_classify_cache_write_full_rewrite_after_five_minute_gap() -> None:
    prev = _turn(at=0.0, in_tok=500, cw5=2000, cr=0)  # context = 2500
    turn = _turn(at=400.0, in_tok=200, cr=100, cw5=2000)  # gap = 400s > 300s
    assert classify_cache_write(turn, prev) == "full_rewrite_after_ttl"


def test_classify_cache_write_short_gap_with_healthy_cache_is_not_a_rewrite() -> None:
    prev = _turn(at=0.0, in_tok=500, cw5=2000, cr=0)
    turn = _turn(at=60.0, in_tok=200, cr=2000, cw5=100)  # short gap, cache read fine
    cause = classify_cache_write(turn, prev)
    assert cause != "full_rewrite_after_ttl"


def test_classify_cache_write_prefix_invalidation_short_gap_cache_collapse() -> None:
    # context=4200, cache healthy
    prev = _turn(at=0.0, in_tok=100, cw5=100, cr=4000)
    # gap=30s (<5min), cache collapsed
    turn = _turn(at=30.0, in_tok=100, cr=10, cw5=3000)
    assert classify_cache_write(turn, prev) == "prefix_invalidation"


def test_classify_cache_write_compaction_context_shrinks_then_rewrites() -> None:
    prev = _turn(at=0.0, in_tok=100, cw5=100, cr=20000)  # context = 20200
    # context = 5200, well under half
    turn = _turn(at=30.0, in_tok=100, cr=100, cw5=5000)
    assert classify_cache_write(turn, prev) == "compaction"


def test_classify_cache_write_large_addition_on_top_of_healthy_cache() -> None:
    prev = _turn(at=0.0, in_tok=100, cw5=100, cr=100)  # context = 300
    # cache mostly intact, huge write
    turn = _turn(at=30.0, in_tok=100, cr=250, cw5=5000)
    assert classify_cache_write(turn, prev) == "large_addition"


# --------------------------------------------------------------------
# resolve_project / load_project_repo_names
# --------------------------------------------------------------------


PROJECT_REPO_NAMES = {
    "agent-orchestration": "hermes-orchestrator",
    "jo-loans": "jo-loans",
}


def test_resolve_project_matches_repo_basename_substring() -> None:
    path = Path(
        "/home/.claude-max-a/projects/-Users-josystem-hermes-orchestrator/s.jsonl"
    )
    assert resolve_project(path, PROJECT_REPO_NAMES) == "agent-orchestration"


def test_resolve_project_matches_an_issue_worktree_variant() -> None:
    path = Path(
        "/home/.claude-max-a/projects/"
        "-Users-josystem-hermes-orchestrator-issue-INFRA-302/s.jsonl"
    )
    assert resolve_project(path, PROJECT_REPO_NAMES) == "agent-orchestration"


def test_resolve_project_no_match_is_unknown() -> None:
    path = Path("/home/.claude-max-a/projects/-Users-josystem-Work-other-thing/s.jsonl")
    assert resolve_project(path, PROJECT_REPO_NAMES) == "unknown"


def test_load_project_repo_names_reads_repo_path_dot_as_repo_root(
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "hermes-orchestrator"
    config_dir = repo_root / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    repo_path: .\n"
        "  jo-loans:\n"
        "    repo_path: /Users/josystem/Work/jo-loans\n"
    )

    names = load_project_repo_names(config_dir / "projects.yaml")

    assert names == {
        "agent-orchestration": "hermes-orchestrator",
        "jo-loans": "jo-loans",
    }


def test_load_project_repo_names_missing_file_is_empty(tmp_path: Path) -> None:
    assert load_project_repo_names(tmp_path / "nope.yaml") == {}


# --------------------------------------------------------------------
# merged_candidates_by_project (read-only join)
# --------------------------------------------------------------------


@pytest.fixture
def state_db(tmp_path: Path) -> Iterator[Database]:
    database = Database.open(tmp_path / "state.db")
    try:
        yield database
    finally:
        database.close()


def _record_settlement(
    database: Database,
    *,
    project_key: str,
    review_id: str,
    outcome: str,
    at: datetime,
    session_id: str = "11111111-2222-4333-8444-555555555555",
) -> None:
    operations = ControlOperations(
        database, events=EventStore(database), now=lambda: at
    )
    operations.record(
        kind="review.settled",
        project_key=project_key,
        cell_id=f"cell-{project_key}",
        session_id=session_id,
        result={"review_id": review_id, "outcome": outcome},
        # Mirrors reviews.py's own receipt writer
        # (``_review_settled_receipt_in``): keyed by review_id, not the
        # default kind:session_id key -- two settlements sharing one
        # session_id (as this fixture's do) must not collide.
        dedup_key=f"review.settled:{review_id}",
    )


def test_merged_candidates_by_project_counts_only_merged_within_window(
    state_db: Database,
) -> None:
    since = NOW - timedelta(days=1)
    _record_settlement(
        state_db,
        project_key="agent-orchestration",
        review_id="rev-ao-1",
        outcome="merged",
        at=NOW - timedelta(hours=2),
    )
    _record_settlement(
        state_db,
        project_key="agent-orchestration",
        review_id="rev-ao-2",
        outcome="merged",
        at=NOW - timedelta(hours=5),
    )
    _record_settlement(
        state_db,
        project_key="jo-loans",
        review_id="rev-jl-1",
        outcome="merged",
        at=NOW - timedelta(hours=1),
    )
    _record_settlement(
        state_db,
        project_key="jo-loans",
        review_id="rev-jl-2",
        outcome="closed",  # not a merge: excluded
        at=NOW - timedelta(hours=1),
    )
    _record_settlement(
        state_db,
        project_key="agent-orchestration",
        review_id="rev-ao-old",
        outcome="merged",
        at=NOW - timedelta(days=3),  # outside the window: excluded
    )

    counts = merged_candidates_by_project(state_db.path, since=since, until=NOW)

    assert counts == {"agent-orchestration": 2, "jo-loans": 1}


def test_merged_candidates_by_project_empty_db_is_empty(state_db: Database) -> None:
    since = NOW - timedelta(days=1)
    assert merged_candidates_by_project(state_db.path, since=since, until=NOW) == {}


# --------------------------------------------------------------------
# build_census / render_markdown -- end to end
# --------------------------------------------------------------------


def _fixture_transcripts(claude_home: Path) -> list[tuple[str, Path]]:
    """A parent (coordinator) session in the agent-orchestration project
    and a child (sub-agent) session in the same project whose second
    turn arrives after a >5 minute gap with a near-full cache rewrite --
    the scenario the acceptance criteria name explicitly."""

    profile = claude_home / ".claude-max-a"
    ao_dir = profile / "projects" / "-Users-josystem-hermes-orchestrator"

    parent = ao_dir / "d1b20230-parent-session.jsonl"
    _write_transcript(
        parent,
        [
            _assistant_line(
                request_id="p1",
                at=NOW - timedelta(hours=3),
                input_tokens=1000,
                cache_write_5m=3000,
                output_tokens=200,
            ),
            _assistant_line(
                request_id="p2",
                at=NOW - timedelta(hours=3) + timedelta(seconds=60),
                input_tokens=100,
                cache_read=3900,
                output_tokens=150,
            ),
        ],
    )

    child = ao_dir / "d1b20230-parent-session" / "subagents" / "agent-xyz.jsonl"
    _write_transcript(
        child,
        [
            _assistant_line(
                request_id="c1",
                at=NOW - timedelta(hours=2),
                input_tokens=500,
                cache_write_5m=2000,
                output_tokens=100,
            ),
            _assistant_line(
                request_id="c2",
                # gap of 400s (> the 5-minute TTL) since c1
                at=NOW - timedelta(hours=2) + timedelta(seconds=400),
                input_tokens=200,
                cache_read=100,
                cache_write_5m=2000,
                output_tokens=150,
            ),
        ],
    )

    return [("max-a", parent), ("max-a", child)]


def test_build_census_reports_cost_per_merged_candidate_project_and_role(
    tmp_path: Path,
) -> None:
    claude_home = tmp_path / "home"
    transcripts = _fixture_transcripts(claude_home)

    result = build_census(
        transcripts=transcripts,
        seat_roles={"d1b20230": "coordinator"},
        project_repo_names=PROJECT_REPO_NAMES,
        merged_by_project={"agent-orchestration": 2},
        since=NOW - timedelta(days=1),
        window_days=1.0,
        generated_at=NOW,
    )

    coordinator_cost = result.project_role_cost[("agent-orchestration", "Coordinator")]
    children_cost = result.project_role_cost[("agent-orchestration", "children")]
    assert coordinator_cost > 0
    assert children_cost > 0

    assert result.cost_per_merged_candidate("agent-orchestration", "Coordinator") == (
        coordinator_cost / 2
    )
    assert result.cost_per_merged_candidate("agent-orchestration", "children") == (
        children_cost / 2
    )
    # A project with no merged candidates in the window can't divide.
    assert result.cost_per_merged_candidate("jo-loans", "Coordinator") is None


def test_build_census_children_share_is_between_zero_and_one(tmp_path: Path) -> None:
    claude_home = tmp_path / "home"
    transcripts = _fixture_transcripts(claude_home)

    result = build_census(
        transcripts=transcripts,
        seat_roles={"d1b20230": "coordinator"},
        project_repo_names=PROJECT_REPO_NAMES,
        merged_by_project={"agent-orchestration": 2},
        since=NOW - timedelta(days=1),
        window_days=1.0,
        generated_at=NOW,
    )

    share = result.children_share()
    assert 0.0 < share < 1.0
    total = result.total_weighted_cost()
    assert result.role_cost["children"] == pytest.approx(share * total)


def test_build_census_classifies_the_five_minute_gap_as_full_rewrite(
    tmp_path: Path,
) -> None:
    claude_home = tmp_path / "home"
    transcripts = _fixture_transcripts(claude_home)

    result = build_census(
        transcripts=transcripts,
        seat_roles={"d1b20230": "coordinator"},
        project_repo_names=PROJECT_REPO_NAMES,
        merged_by_project={"agent-orchestration": 2},
        since=NOW - timedelta(days=1),
        window_days=1.0,
        generated_at=NOW,
    )

    assert result.cause_tokens.get("full_rewrite_after_ttl", 0) == 2000
    assert result.cause_share("full_rewrite_after_ttl") > 0.0


def test_build_census_context_percentiles_cover_every_turn(tmp_path: Path) -> None:
    claude_home = tmp_path / "home"
    transcripts = _fixture_transcripts(claude_home)

    result = build_census(
        transcripts=transcripts,
        seat_roles={"d1b20230": "coordinator"},
        project_repo_names=PROJECT_REPO_NAMES,
        merged_by_project={"agent-orchestration": 2},
        since=NOW - timedelta(days=1),
        window_days=1.0,
        generated_at=NOW,
    )

    assert len(result.context_sizes) == 4  # p1, p2, c1, c2
    assert result.context_p90() >= result.context_p50()
    assert result.context_p50() == percentile(result.context_sizes, 50)


def test_render_markdown_contains_every_acceptance_figure(tmp_path: Path) -> None:
    claude_home = tmp_path / "home"
    transcripts = _fixture_transcripts(claude_home)

    result = build_census(
        transcripts=transcripts,
        seat_roles={"d1b20230": "coordinator"},
        project_repo_names=PROJECT_REPO_NAMES,
        merged_by_project={"agent-orchestration": 2},
        since=NOW - timedelta(days=1),
        window_days=1.0,
        generated_at=NOW,
    )

    markdown = render_markdown(result)

    # cost per merged candidate, per project and role
    assert "cost / merged candidate" in markdown
    assert "| agent-orchestration | Coordinator |" in markdown
    assert "| agent-orchestration | children |" in markdown

    # children's share
    assert "children's share of total weighted cost:" in markdown

    # the rewrite-after-gap share (cache-write causes)
    assert "full_rewrite_after_ttl" in markdown
    for cause in CAUSE_LABELS:
        assert f"| {cause} |" in markdown

    # context-size p50/p90
    assert "p50:" in markdown
    assert "p90:" in markdown


def test_render_markdown_zero_merged_candidates_does_not_divide_by_zero(
    tmp_path: Path,
) -> None:
    claude_home = tmp_path / "home"
    transcripts = _fixture_transcripts(claude_home)

    result = build_census(
        transcripts=transcripts,
        seat_roles={"d1b20230": "coordinator"},
        project_repo_names=PROJECT_REPO_NAMES,
        merged_by_project={},  # nothing merged this window
        since=NOW - timedelta(days=1),
        window_days=1.0,
        generated_at=NOW,
    )

    markdown = render_markdown(result)
    assert "— (0 merged)" in markdown


# --------------------------------------------------------------------
# run_census -- the full orchestration a daily cron/LaunchAgent runs
# --------------------------------------------------------------------


def test_run_census_writes_the_daily_markdown_file(tmp_path: Path) -> None:
    claude_home = tmp_path / "home"
    _fixture_transcripts(claude_home)

    repo_root = tmp_path / "hermes-orchestrator"
    config_dir = repo_root / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "projects.yaml").write_text(
        "projects:\n  agent-orchestration:\n    repo_path: .\n"
    )

    database = Database.open(tmp_path / "state.db")
    try:
        _record_settlement(
            database,
            project_key="agent-orchestration",
            review_id="rev-ao-1",
            outcome="merged",
            at=NOW - timedelta(hours=2),
        )
    finally:
        database.close()

    out_path = tmp_path / "usage" / "token-latest.md"
    result = run_census(
        claude_home=claude_home,
        db_path=tmp_path / "state.db",
        out_path=out_path,
        projects_config=config_dir / "projects.yaml",
        seat_map_path=None,
        window_days=1.0,
        now=NOW,
    )

    assert out_path.exists()
    written = out_path.read_text()
    assert written == render_markdown(result)
    assert "# Token cost census" in written
    assert result.merged_by_project == {"agent-orchestration": 1}
