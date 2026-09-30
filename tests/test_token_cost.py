"""Folded token-cost snapshot tests (INFRA-439).

Covers :mod:`hermes_orchestrator.token_cost`, the daemon-tick
counterpart to the retired ``operator-tools/token-cost.py`` script and
its ``com.josystem.token-cost`` launchd job: fleet-wide transcript
accounting (:func:`build_token_cost_snapshot`), the trend file the
daemon appends to and the once-a-day self-gating that replaces the
launchd ``StartCalendarInterval`` cadence (:func:`token_cost_tick`).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hermes_orchestrator.token_cost import (
    MIN_SNAPSHOT_INTERVAL,
    TREND_RELATIVE_PATH,
    build_token_cost_snapshot,
    token_cost_tick,
)

NOW = datetime(2026, 9, 23, 12, 0, 0, tzinfo=UTC)


def _assistant_line(*, request_id: str, cache_read: int, output_tokens: int) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "requestId": request_id,
            "timestamp": "2026-09-23T11:00:00Z",
            "message": {
                "model": "claude",
                "usage": {
                    "input_tokens": 10,
                    "output_tokens": output_tokens,
                    "cache_read_input_tokens": cache_read,
                    "cache_creation_input_tokens": 0,
                },
            },
        }
    )


def _write_transcript(
    path: Path, lines: list[str], *, mtime: float | None = None
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    if mtime is not None:
        import os

        os.utime(path, (mtime, mtime))


# --------------------------------------------------------------------
# build_token_cost_snapshot
# --------------------------------------------------------------------


def test_build_snapshot_sums_by_kind_and_session(tmp_path: Path) -> None:
    profile = tmp_path / ".claude-max-a"
    lead_transcript = profile / "projects" / "proj" / "session123.jsonl"
    _write_transcript(
        lead_transcript,
        [_assistant_line(request_id="r1", cache_read=1000, output_tokens=50)],
    )
    subagent_transcript = (
        profile / "projects" / "proj" / "session123" / "subagents" / "agent-xyz.jsonl"
    )
    _write_transcript(
        subagent_transcript,
        [_assistant_line(request_id="r2", cache_read=200, output_tokens=10)],
    )

    snapshot = build_token_cost_snapshot(now=NOW, claude_home=tmp_path)

    assert snapshot.cache_read == 1200
    assert snapshot.output == 60
    assert snapshot.messages == 2
    assert snapshot.by_kind["lead/coordinator"] == {
        "cache_read": 1000,
        "output": 50,
        "messages": 1,
        "ctx_per_msg": 1000,
    }
    assert snapshot.by_kind["subagent"] == {
        "cache_read": 200,
        "output": 10,
        "messages": 1,
        "ctx_per_msg": 200,
    }
    assert snapshot.top_sessions[0]["profile"] == "max-a"
    assert snapshot.top_sessions[0]["session"] == "session1"
    assert snapshot.top_sessions[0]["cache_read"] == 1000
    assert snapshot.window_hours == 24.0
    assert snapshot.at == NOW.isoformat(timespec="seconds")


def test_build_snapshot_excludes_transcripts_outside_the_window(tmp_path: Path) -> None:
    profile = tmp_path / ".claude-max-a"
    old_transcript = profile / "projects" / "proj" / "stale.jsonl"
    old_mtime = (NOW - timedelta(hours=48)).timestamp()
    _write_transcript(
        old_transcript,
        [_assistant_line(request_id="r1", cache_read=999, output_tokens=1)],
        mtime=old_mtime,
    )

    snapshot = build_token_cost_snapshot(
        now=NOW, claude_home=tmp_path, window_hours=24.0
    )

    assert snapshot.cache_read == 0
    assert snapshot.messages == 0
    assert snapshot.by_kind == {}


def test_build_snapshot_dedupes_streamed_requestid_lines(tmp_path: Path) -> None:
    """The original script counted every streamed ``usage`` line for a
    requestId as its own message and summed its (partial) tokens; this
    reuses ``scan_usage``'s dedupe, so a request that streamed a
    partial line and then its final, complete line counts once, at the
    final line's tokens -- not twice, and not under-counted."""

    profile = tmp_path / ".claude-max-a"
    transcript = profile / "projects" / "proj" / "session456.jsonl"
    _write_transcript(
        transcript,
        [
            _assistant_line(request_id="r1", cache_read=100, output_tokens=2),
            _assistant_line(request_id="r1", cache_read=500, output_tokens=80),
        ],
    )

    snapshot = build_token_cost_snapshot(now=NOW, claude_home=tmp_path)

    assert snapshot.cache_read == 500
    assert snapshot.output == 80
    assert snapshot.messages == 1


def test_build_snapshot_ignores_a_directory_with_no_projects_subdir(
    tmp_path: Path,
) -> None:
    profile = tmp_path / ".claude-max-a"
    profile.mkdir(parents=True)

    snapshot = build_token_cost_snapshot(now=NOW, claude_home=tmp_path)

    assert snapshot.cache_read == 0
    assert snapshot.messages == 0


def test_build_snapshot_with_no_profiles_is_a_measured_zero(tmp_path: Path) -> None:
    snapshot = build_token_cost_snapshot(now=NOW, claude_home=tmp_path)

    assert snapshot.cache_read == 0
    assert snapshot.output == 0
    assert snapshot.messages == 0
    assert snapshot.by_kind == {}
    assert snapshot.top_sessions == ()


# --------------------------------------------------------------------
# token_cost_tick -- the daemon entry point, self-gating and the write
# --------------------------------------------------------------------


def test_token_cost_tick_writes_one_line_when_due(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    claude_home = tmp_path / "home"
    profile = claude_home / ".claude-max-a"
    _write_transcript(
        profile / "projects" / "proj" / "session789.jsonl",
        [_assistant_line(request_id="r1", cache_read=42, output_tokens=7)],
    )

    snapshot = token_cost_tick(state_dir=state_dir, now=NOW, claude_home=claude_home)

    assert snapshot is not None
    assert snapshot.cache_read == 42
    trend_path = state_dir / TREND_RELATIVE_PATH
    lines = trend_path.read_text().splitlines()
    assert len(lines) == 1
    recorded = json.loads(lines[0])
    assert recorded["cache_read"] == 42
    assert recorded["at"] == NOW.isoformat(timespec="seconds")


def test_token_cost_tick_self_gates_within_the_minimum_interval(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    claude_home = tmp_path / "home"

    first = token_cost_tick(state_dir=state_dir, now=NOW, claude_home=claude_home)
    assert first is not None

    soon_after = NOW + timedelta(hours=1)
    second = token_cost_tick(
        state_dir=state_dir, now=soon_after, claude_home=claude_home
    )
    assert second is None

    trend_path = state_dir / TREND_RELATIVE_PATH
    assert len(trend_path.read_text().splitlines()) == 1


def test_token_cost_tick_fires_again_once_the_minimum_interval_has_passed(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    claude_home = tmp_path / "home"

    first = token_cost_tick(state_dir=state_dir, now=NOW, claude_home=claude_home)
    assert first is not None

    later = NOW + MIN_SNAPSHOT_INTERVAL + timedelta(minutes=1)
    second = token_cost_tick(state_dir=state_dir, now=later, claude_home=claude_home)
    assert second is not None

    trend_path = state_dir / TREND_RELATIVE_PATH
    lines = trend_path.read_text().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["at"] == later.isoformat(timespec="seconds")


def test_token_cost_tick_treats_a_missing_trend_file_as_due(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    claude_home = tmp_path / "home"

    snapshot = token_cost_tick(state_dir=state_dir, now=NOW, claude_home=claude_home)

    assert snapshot is not None


def test_token_cost_tick_treats_a_corrupt_trend_file_as_due(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    claude_home = tmp_path / "home"
    trend_path = state_dir / TREND_RELATIVE_PATH
    trend_path.parent.mkdir(parents=True)
    trend_path.write_text("not json at all\n")

    snapshot = token_cost_tick(state_dir=state_dir, now=NOW, claude_home=claude_home)

    assert snapshot is not None
    lines = trend_path.read_text().splitlines()
    assert len(lines) == 2
    assert lines[0] == "not json at all"
