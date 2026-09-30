"""Pure managed-child evidence classification (INFRA-215)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.child_evidence import (
    ChildEvidence,
    CurrentExecution,
    format_age,
    scan_invocation_bindings,
    scan_launch_results,
    scan_notification_invocations,
    scan_notification_records,
    scan_notifications,
    spawn_tool_use_id,
)

NOW = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)


def notification_line(task_id: str, status: str, tool_use_id: str) -> str:
    return (
        '{"type":"user","message":{"content":[{"type":"text","text":'
        '"<task-notification><task-id>' + task_id + "</task-id>"
        "<tool-use-id>" + tool_use_id + "</tool-use-id>"
        "<status>" + status + "</status></task-notification>"
        '"}]}}'
    )


def notification_line_with_timestamp(
    task_id: str,
    status: str,
    tool_use_id: str | None = None,
    *,
    timestamp: str | None = None,
) -> str:
    """The real ``queue-operation`` shape a live transcript carries for
    a ``<task-notification>`` (``tests/fixtures/native_subagent_hooks/
    parent_transcript_excerpt.jsonl`` line 6): a top-level ``timestamp``
    field alongside the notification body -- the exact field INFRA-363
    attribution reads via ``scan_notification_records``."""

    body = (
        "<task-notification><task-id>" + task_id + "</task-id>"
        + (
            f"<tool-use-id>{tool_use_id}</tool-use-id>"
            if tool_use_id is not None
            else ""
        )
        + "<status>" + status + "</status></task-notification>"
    )
    record: dict[str, object] = {
        "type": "queue-operation",
        "operation": "enqueue",
        "content": body,
    }
    if timestamp is not None:
        record["timestamp"] = timestamp
    return json.dumps(record)


def write_transcript(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n")


def touch_with_mtime(path: Path, when: datetime) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    timestamp = when.timestamp()
    os.utime(path, (timestamp, timestamp))


def test_notification_completed_wins_with_tool_use_id(tmp_path: Path) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [notification_line("child-a", "completed", "toolu_123")],
    )
    evidence = ChildEvidence.from_transcript(transcript)

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "completed"
    assert observation.tool_use_id == "toolu_123"
    assert observation.child_id == "child-a"


def test_notification_failed_and_killed_both_map_to_failed(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line("child-a", "failed", "toolu_a"),
            notification_line("child-b", "killed", "toolu_b"),
        ],
    )
    evidence = ChildEvidence.from_transcript(transcript)

    assert (
        evidence.observe(
            "child-a", now=NOW, stale_after=timedelta(hours=2)
        ).status
        == "failed"
    )
    assert (
        evidence.observe(
            "child-b", now=NOW, stale_after=timedelta(hours=2)
        ).status
        == "failed"
    )


def test_no_notification_recent_subagent_jsonl_is_live(tmp_path: Path) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    evidence = ChildEvidence.from_transcript(transcript)
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=5))

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "live"
    assert observation.last_activity == NOW - timedelta(minutes=5)
    assert "active" in observation.evidence


def test_old_subagent_jsonl_is_inactive(tmp_path: Path) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    evidence = ChildEvidence.from_transcript(transcript)
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(hours=5))

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "inactive"
    assert observation.last_activity == NOW - timedelta(hours=5)
    assert "no activity for" in observation.evidence


def test_meta_json_tool_use_id_is_carried_onto_live_and_inactive(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    evidence = ChildEvidence.from_transcript(transcript)
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True)
    (subagents_dir / "agent-child-a.meta.json").write_text(
        '{"agentType": "general-purpose", "toolUseId": "toolu_meta"}'
    )
    touch_with_mtime(
        subagents_dir / "agent-child-a.jsonl", NOW - timedelta(minutes=1)
    )

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "live"
    assert observation.tool_use_id == "toolu_meta"


def test_nothing_at_all_is_unknown(tmp_path: Path) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    evidence = ChildEvidence.from_transcript(transcript)

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "unknown"
    assert observation.evidence == "no managed-child artefacts"
    assert observation.tool_use_id is None
    assert observation.last_activity is None


def test_no_transcript_and_no_subagents_dir_is_unknown() -> None:
    evidence = ChildEvidence(transcript_path=None, subagents_dir=None)

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "unknown"


def test_missing_transcript_file_is_tolerated(tmp_path: Path) -> None:
    """A transcript path that names a file that does not exist on disk
    (e.g. the lead session's transcript was rotated away) must never
    raise -- it simply carries no notification evidence."""

    transcript = tmp_path / "gone.jsonl"
    evidence = ChildEvidence.from_transcript(transcript)

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "unknown"


def test_malformed_transcript_lines_are_tolerated(tmp_path: Path) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            "{not even close to json",
            '{"message": {"content": "<task-notification><task-id>',
            "",
            "\x00\x01 binary garbage <task-notification> unmatched",
            notification_line("child-a", "completed", "toolu_ok"),
        ],
    )
    evidence = ChildEvidence.from_transcript(transcript)

    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "completed"
    assert observation.tool_use_id == "toolu_ok"


def test_scan_notifications_returns_every_child_in_one_pass(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line("child-a", "completed", "toolu_a"),
            notification_line("child-b", "failed", "toolu_b"),
        ],
    )

    result = scan_notifications(transcript)

    assert result == {
        "child-a": ("completed", "toolu_a"),
        "child-b": ("failed", "toolu_b"),
    }


def test_scan_notifications_missing_file_returns_empty(tmp_path: Path) -> None:
    assert scan_notifications(tmp_path / "missing.jsonl") == {}


def test_from_transcript_derives_the_subagents_directory(tmp_path: Path) -> None:
    transcript = tmp_path / "projects" / "slug" / "session-123.jsonl"
    evidence = ChildEvidence.from_transcript(transcript)

    assert evidence.transcript_path == transcript
    assert (
        evidence.subagents_dir
        == tmp_path / "projects" / "slug" / "session-123" / "subagents"
    )


def test_format_age_hours_and_minutes() -> None:
    assert format_age(timedelta(minutes=5)) == "5m"
    assert format_age(timedelta(hours=2, minutes=3)) == "2h03m"
    assert format_age(timedelta(hours=13)) == "13h00m"
    assert format_age(timedelta(seconds=-5)) == "0m"


# --- INFRA-322 (Sol correction 8e5d1413): launch-result -> invocation ---


def launch_result_line(agent_id: str, tool_use_id: str) -> str:
    """The exact shape a real lead transcript carries for every Agent
    launch (verified on a live lead transcript): a top-level
    ``toolUseResult.agentId`` and a ``message.content`` ``tool_result``
    block naming the launching ``tool_use_id``, alongside the other
    fields (``isAsync``, ``status``, ``description``) the real producer
    also writes but this mapping never reads."""

    return json.dumps(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": tool_use_id,
                        "content": [{"type": "text", "text": "Launched"}],
                    }
                ],
            },
            "toolUseResult": {
                "agentId": agent_id,
                "isAsync": True,
                "status": "pending",
                "description": "Do the thing",
            },
        }
    )


def test_scan_launch_results_yields_agent_to_tool_use_id(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            launch_result_line("agent-1", "toolu_01PZ111"),
            "{not even close to json",
            launch_result_line("agent-2", "toolu_01PZ222"),
            notification_line("agent-1", "completed", "toolu_notif"),
        ],
    )

    result = scan_launch_results(transcript)

    assert result == {
        "agent-1": {"toolu_01PZ111"},
        "agent-2": {"toolu_01PZ222"},
    }


def test_scan_launch_results_keeps_a_differing_later_value_as_a_second_candidate(
    tmp_path: Path,
) -> None:
    """Conflicting launch-result evidence for the SAME agent id must
    never be silently overwritten by "latest wins" -- both candidates
    survive so the caller (bind_invocations) can call it ambiguous."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            launch_result_line("agent-1", "toolu_first"),
            launch_result_line("agent-1", "toolu_second"),
        ],
    )

    result = scan_launch_results(transcript)

    assert result == {"agent-1": {"toolu_first", "toolu_second"}}


def test_scan_launch_results_missing_file_returns_empty(tmp_path: Path) -> None:
    assert scan_launch_results(tmp_path / "missing.jsonl") == {}


def test_scan_invocation_bindings_merges_launch_and_notification_evidence(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            launch_result_line("agent-1", "toolu_launch"),
            notification_line("agent-1", "completed", "toolu_launch"),
            notification_line("agent-2", "failed", "toolu_notify_only"),
        ],
    )

    result = scan_invocation_bindings(transcript)

    assert result == {
        "agent-1": {"toolu_launch"},
        "agent-2": {"toolu_notify_only"},
    }


# --- INFRA-322 (Sol correction 6fab3b62): notification invocation candidates ---


def test_scan_notification_invocations_keeps_every_distinct_tool_use_id(
    tmp_path: Path,
) -> None:
    """Two notifications for agent-A naming toolu_A then toolu_B must
    both survive as candidates -- unlike ``scan_notifications``, which
    exists only for liveness and legitimately keeps just the last."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line("agent-A", "completed", "toolu_A"),
            notification_line("agent-A", "completed", "toolu_B"),
        ],
    )

    assert scan_notification_invocations(transcript) == {
        "agent-A": {"toolu_A", "toolu_B"}
    }
    # The liveness scan is untouched: last status/tool-use-id wins.
    assert scan_notifications(transcript) == {
        "agent-A": ("completed", "toolu_B")
    }


def test_scan_notification_invocations_is_order_independent(
    tmp_path: Path,
) -> None:
    """Reversing the two notifications yields the identical candidate
    set -- the contradiction is evidenced regardless of arrival order."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line("agent-A", "completed", "toolu_B"),
            notification_line("agent-A", "completed", "toolu_A"),
        ],
    )

    assert scan_notification_invocations(transcript) == {
        "agent-A": {"toolu_A", "toolu_B"}
    }


def test_scan_notification_invocations_missing_file_returns_empty(
    tmp_path: Path,
) -> None:
    assert scan_notification_invocations(tmp_path / "missing.jsonl") == {}


def test_scan_invocation_bindings_preserves_conflicting_notifications(
    tmp_path: Path,
) -> None:
    """The merged view used by ``scan_invocation_bindings`` must not
    lose a notification-only conflict, and still merges in any launch
    candidate for the same or a different child."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line("agent-A", "completed", "toolu_A"),
            notification_line("agent-A", "completed", "toolu_B"),
            launch_result_line("agent-A", "toolu_launch"),
        ],
    )

    result = scan_invocation_bindings(transcript)

    assert result == {"agent-A": {"toolu_A", "toolu_B", "toolu_launch"}}


# --- spawn_tool_use_id (correction d1dc74cc, section 7.1) -------------------


def _write_meta(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload))


def test_spawn_tool_use_id_reads_the_sibling_meta_json(tmp_path: Path) -> None:
    """The exact real-producer shape captured in
    ``tests/fixtures/native_subagent_hooks/agent-<id>.meta.json``."""

    agent_transcript = tmp_path / "subagents" / "agent-agent-1.jsonl"
    _write_meta(
        agent_transcript.with_suffix(".meta.json"),
        {
            "agentType": "general-purpose",
            "description": "Initial worker agent",
            "toolUseId": "toolu_01Mxrrkx1w7a1VtwZpEjBipJ",
            "spawnDepth": 1,
        },
    )

    assert (
        spawn_tool_use_id(agent_transcript) == "toolu_01Mxrrkx1w7a1VtwZpEjBipJ"
    )
    # A plain ``str`` path is accepted identically to a ``Path``.
    assert (
        spawn_tool_use_id(str(agent_transcript))
        == "toolu_01Mxrrkx1w7a1VtwZpEjBipJ"
    )


def test_spawn_tool_use_id_from_the_real_captured_fixture() -> None:
    fixture = (
        Path(__file__).parent
        / "fixtures"
        / "native_subagent_hooks"
        / "agent-a9fec22336141123b.jsonl"
    )
    assert spawn_tool_use_id(fixture) == "toolu_01Mxrrkx1w7a1VtwZpEjBipJ"


def test_spawn_tool_use_id_is_none_for_no_path() -> None:
    assert spawn_tool_use_id(None) is None


def test_spawn_tool_use_id_is_none_when_the_meta_file_is_missing(
    tmp_path: Path,
) -> None:
    assert spawn_tool_use_id(tmp_path / "subagents" / "agent-x.jsonl") is None


def test_spawn_tool_use_id_is_none_for_malformed_json(tmp_path: Path) -> None:
    agent_transcript = tmp_path / "agent-x.jsonl"
    agent_transcript.with_suffix(".meta.json").write_text("{not json")

    assert spawn_tool_use_id(agent_transcript) is None


def test_spawn_tool_use_id_is_none_for_a_non_object_document(
    tmp_path: Path,
) -> None:
    agent_transcript = tmp_path / "agent-x.jsonl"
    agent_transcript.with_suffix(".meta.json").write_text("[1, 2, 3]")

    assert spawn_tool_use_id(agent_transcript) is None


def test_spawn_tool_use_id_is_none_when_tool_use_id_is_missing_or_blank(
    tmp_path: Path,
) -> None:
    agent_transcript = tmp_path / "agent-x.jsonl"
    _write_meta(
        agent_transcript.with_suffix(".meta.json"), {"agentType": "general-purpose"}
    )
    assert spawn_tool_use_id(agent_transcript) is None

    _write_meta(agent_transcript.with_suffix(".meta.json"), {"toolUseId": "   "})
    assert spawn_tool_use_id(agent_transcript) is None

    _write_meta(agent_transcript.with_suffix(".meta.json"), {"toolUseId": 12345})
    assert spawn_tool_use_id(agent_transcript) is None


# --- INFRA-363 (regression follow-up to INFRA-359; corrective review after
# a Root/PR2 Helper counterexample): current-execution-aware, identity-
# grouped notification attribution -----------------------------------------


def test_scan_notification_records_keeps_every_occurrence_with_timestamp(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_1",
                timestamp="2026-09-17T03:56:47.024Z",
            ),
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_1",
                timestamp="2026-09-17T03:57:43.014Z",
            ),
        ],
    )

    result = scan_notification_records(transcript)

    assert set(result) == {"child-a"}
    records = result["child-a"]
    assert len(records) == 2
    assert [record.recorded_at for record in records] == [
        datetime(2026, 9, 17, 3, 56, 47, 24000, tzinfo=UTC),
        datetime(2026, 9, 17, 3, 57, 43, 14000, tzinfo=UTC),
    ]
    for record in records:
        assert record.status == "completed"
        assert record.tool_use_id == "toolu_1"
        assert "toolu_1" in record.body


def test_scan_notification_records_missing_or_malformed_timestamp_is_none(
    tmp_path: Path,
) -> None:
    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp("child-a", "completed", "toolu_1"),
            notification_line_with_timestamp(
                "child-b", "completed", "toolu_2", timestamp="not-a-timestamp"
            ),
            notification_line_with_timestamp(
                "child-c",
                "completed",
                "toolu_3",
                timestamp="2026-09-17T03:56:47",
            ),
        ],
    )

    result = scan_notification_records(transcript)

    assert result["child-a"][0].recorded_at is None
    assert result["child-b"][0].recorded_at is None
    # Naive (no UTC offset) is treated as malformed -- never guessed.
    assert result["child-c"][0].recorded_at is None


def test_scan_notification_records_missing_file_returns_empty(
    tmp_path: Path,
) -> None:
    assert scan_notification_records(tmp_path / "missing.jsonl") == {}


def _observe_with_current(
    transcript: Path,
    child_id: str,
    *,
    execution: int,
    started_at: datetime | None,
    tool_use_id: str | None,
    now: datetime = NOW,
):
    evidence = ChildEvidence.from_transcript(transcript)
    return evidence.observe(
        child_id,
        now=now,
        stale_after=timedelta(hours=2),
        current=CurrentExecution(
            execution=execution, started_at=started_at, tool_use_id=tool_use_id
        ),
    )


def test_observe_current_bound_match_settles_regardless_of_timestamp(
    tmp_path: Path,
) -> None:
    """A notification naming the CURRENT execution's own bound
    tool-use-id is its terminal outcome, whatever its timing -- exact
    identity always wins over timing (INFRA-363 corrective review
    point 3: only an EXACT id match is unconditional)."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [notification_line_with_timestamp("child-a", "completed", "toolu_bound")],
    )

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=2,
        started_at=NOW,
        tool_use_id="toolu_bound",
    )

    assert observation.status == "completed"
    assert observation.tool_use_id == "toolu_bound"


def test_observe_current_bound_mismatch_with_earlier_timestamp_is_historical(
    tmp_path: Path,
) -> None:
    """(point 3) A notification naming a DIFFERENT bound invocation is
    NOT automatically historical -- it is proven historical only by a
    recorded time strictly before the current execution's own
    ``started_at``, in which case it is ignored and the child falls
    through to its own live subagent transcript."""

    transcript = tmp_path / "lead.jsonl"
    started_at = NOW - timedelta(minutes=10)
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_old",
                timestamp="2026-09-07T11:00:00.000Z",
            )
        ],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=5))

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=3,
        started_at=started_at,
        tool_use_id="toolu_current",
    )

    assert observation.status == "live"
    assert "active" in observation.evidence


def test_observe_current_bound_mismatch_without_proof_is_unknown_not_historical(
    tmp_path: Path,
) -> None:
    """(point 3) A different bound id with NO usable timestamp is
    conflicting/foreign evidence, not automatically historical
    provenance -- ``"unknown"``, never discarded into liveness."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [notification_line_with_timestamp("child-a", "completed", "toolu_old")],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=5))

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=3,
        started_at=NOW,
        tool_use_id="toolu_current",
    )

    assert observation.status == "unknown"
    assert observation.tool_use_id is None


def test_observe_current_bound_mismatch_with_later_timestamp_is_unknown(
    tmp_path: Path,
) -> None:
    """(point 3) A different bound id whose recorded time is AT OR
    AFTER the current execution's own start cannot be dismissed as
    historical either -- still ``"unknown"``, never live, never
    completed."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_old",
                timestamp="2026-09-07T13:00:00.000Z",
            )
        ],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=5))

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=3,
        started_at=NOW,
        tool_use_id="toolu_current",
    )

    assert observation.status == "unknown"


def test_observe_current_unbound_notification_at_or_after_start_is_uncertain(
    tmp_path: Path,
) -> None:
    """(point 1) The current execution is open and unbound; a
    notification whose recorded time is AT OR AFTER ``started_at`` is
    current-UNCERTAIN, not proof of completion -- a delayed or
    re-echoed PRIOR completion can cross a resume boundary, so this
    never settles and is never counted live: ``"unknown"``."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "a8e2fd48eec5967e7",
                "completed",
                "toolu_new",
                timestamp="2026-09-17T04:12:00.000Z",
            )
        ],
    )

    observation = _observe_with_current(
        transcript,
        "a8e2fd48eec5967e7",
        execution=3,
        started_at=datetime(2026, 9, 17, 4, 9, 3, 426771, tzinfo=UTC),
        tool_use_id=None,
    )

    assert observation.status == "unknown"
    assert observation.tool_use_id is None


def test_observe_current_unbound_historical_notification_falls_through_to_live(
    tmp_path: Path,
) -> None:
    """The exact live INFRA-363 regression (``resumed-accounting-live-
    evidence.json``): O1 child ``a8e2fd48eec5967e7`` execution 3 started
    04:09:03.426771Z with a NULL tool-use-id; the parent transcript
    still carries execution 2's HISTORICAL completion notification
    (``toolu_01TJYknEGvvB3iLhnvmPwb1Y``, itself unbound on any row) at
    03:56:47.024Z and 03:57:43.014Z -- both provably before
    ``started_at``. The gate must classify this from the child's own
    fresh transcript activity (04:14:54.960699Z, which itself postdates
    ``started_at`` -- point 4), not the stale notification."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "a8e2fd48eec5967e7",
                "completed",
                "toolu_01TJYknEGvvB3iLhnvmPwb1Y",
                timestamp="2026-09-17T03:56:47.024Z",
            ),
            notification_line_with_timestamp(
                "a8e2fd48eec5967e7",
                "completed",
                "toolu_01TJYknEGvvB3iLhnvmPwb1Y",
                timestamp="2026-09-17T03:57:43.014Z",
            ),
        ],
    )
    subagent_jsonl = (
        transcript.with_suffix("") / "subagents" / "agent-a8e2fd48eec5967e7.jsonl"
    )
    touch_with_mtime(
        subagent_jsonl, datetime(2026, 9, 17, 4, 14, 54, 960699, tzinfo=UTC)
    )

    observation = _observe_with_current(
        transcript,
        "a8e2fd48eec5967e7",
        execution=3,
        started_at=datetime(2026, 9, 17, 4, 9, 3, 426771, tzinfo=UTC),
        tool_use_id=None,
        now=datetime(2026, 9, 17, 4, 15, 0, tzinfo=UTC),
    )

    assert observation.status == "live"
    assert observation.last_activity == datetime(
        2026, 9, 17, 4, 14, 54, 960699, tzinfo=UTC
    )


def test_observe_same_identity_echoed_twice_groups_by_earliest_occurrence(
    tmp_path: Path,
) -> None:
    """The Root/PR2 Helper counterexample: the SAME completion
    notification (same child id and tool-use-id) appears TWICE -- a
    ``queue-operation`` record at ``started_at - 60s`` and an echoed
    ``user`` record at ``started_at + 10s`` -- while the current
    execution is unbound with fresh child transcript activity. Per-
    RECORD attribution would see the echo (recorded after start) as
    ambiguous/uncertain in isolation; per-IDENTITY attribution groups
    both occurrences and uses the EARLIEST recorded time, which
    precedes ``started_at`` -- historical, ignored, falling through to
    the child's own (postdating) transcript activity: ``"live"``, never
    an uncertain terminal that would have refused to count it, and
    never a settlement of the unbound execution."""

    transcript = tmp_path / "lead.jsonl"
    started_at = datetime(2026, 9, 17, 4, 9, 3, tzinfo=UTC)
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_shared",
                timestamp="2026-09-17T04:08:03.000Z",  # started_at - 60s
            ),
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_shared",
                timestamp="2026-09-17T04:09:13.000Z",  # started_at + 10s
            ),
        ],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, started_at + timedelta(minutes=5))

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=3,
        started_at=started_at,
        tool_use_id=None,
        now=started_at + timedelta(minutes=6),
    )

    assert observation.status == "live"


def test_observe_current_unbound_missing_timestamp_is_unknown(
    tmp_path: Path,
) -> None:
    """A notification that names a real tool-use-id (so it is NOT the
    identity-less shape) but carries no usable timestamp, against an
    unbound current execution, can be proven neither current nor
    historical -- ``"unknown"``, never guessed live or completed."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [notification_line_with_timestamp("child-a", "completed", "toolu_x")],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=1))

    observation = _observe_with_current(
        transcript, "child-a", execution=2, started_at=NOW, tool_use_id=None
    )

    assert observation.status == "unknown"
    assert observation.tool_use_id is None


def test_observe_current_unbound_started_at_none_is_unknown(
    tmp_path: Path,
) -> None:
    """The caller's own ``started_at`` could not be parsed -- even a
    well-formed ``recorded_at`` can never be compared against it, so
    this is unattributable rather than a guess."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_x",
                timestamp="2026-09-17T04:12:00.000Z",
            )
        ],
    )

    observation = _observe_with_current(
        transcript, "child-a", execution=2, started_at=None, tool_use_id=None
    )

    assert observation.status == "unknown"


def test_observe_cross_child_ambiguous_tool_use_id_is_unknown_for_both(
    tmp_path: Path,
) -> None:
    """The same tool-use-id claimed by two different children's
    notifications is genuinely ambiguous evidence -- neither child is
    ever settled from it, whatever either one's own binding looks
    like."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_shared",
                timestamp="2026-09-17T04:12:00.000Z",
            ),
            notification_line_with_timestamp(
                "child-b",
                "completed",
                "toolu_shared",
                timestamp="2026-09-17T04:12:00.000Z",
            ),
        ],
    )

    observation_a = _observe_with_current(
        transcript,
        "child-a",
        execution=1,
        started_at=NOW - timedelta(hours=1),
        tool_use_id=None,
    )
    observation_b = _observe_with_current(
        transcript,
        "child-b",
        execution=1,
        started_at=NOW - timedelta(hours=1),
        tool_use_id="toolu_shared",
    )

    assert observation_a.status == "unknown"
    assert observation_b.status == "unknown"


# --- point 2: identity-less (legacy) notifications are judged by timing,
# exactly like any other unbound-candidate notification -- never
# unconditionally "current" ------------------------------------------------


def test_observe_identity_less_notification_before_start_is_historical(
    tmp_path: Path,
) -> None:
    """(point 2) An OLD identity-less notification (no tool-use-id at
    all) recorded strictly before the current execution's own start is
    historical -- ignored, falling through to transcript liveness --
    never treated as this execution's own outcome merely because it
    carries no id to contradict."""

    transcript = tmp_path / "lead.jsonl"
    started_at = NOW - timedelta(minutes=10)
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                tool_use_id=None,
                timestamp="2026-09-07T11:00:00.000Z",
            )
        ],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=5))

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=started_at, tool_use_id=None
    )

    assert observation.status == "live"


def test_observe_identity_less_notification_at_or_after_start_is_uncertain(
    tmp_path: Path,
) -> None:
    """(point 2) An identity-less notification recorded AT OR AFTER
    the current execution's own start is current-uncertain -- exactly
    like a real-id notification would be -- never unconditionally
    ``"current"``: an old identity-less notification could otherwise
    mask or retire a genuinely newer execution."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "failed",
                tool_use_id=None,
                timestamp="2026-09-07T13:00:00.000Z",
            )
        ],
    )

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=NOW, tool_use_id=None
    )

    assert observation.status == "unknown"


def test_observe_identity_less_notification_missing_timestamp_is_unknown(
    tmp_path: Path,
) -> None:
    """(point 2) An identity-less notification with NO timestamp field
    at all is unattributable -- ``"unknown"``, never guessed current
    the way the earlier draft treated every id-less notification."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [notification_line_with_timestamp("child-a", "failed", tool_use_id=None)],
    )

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=NOW, tool_use_id=None
    )

    assert observation.status == "unknown"
    assert observation.tool_use_id is None


def test_observe_two_identity_less_notifications_are_never_grouped_together(
    tmp_path: Path,
) -> None:
    """INFRA-363 pre-submission critique / Root+Merger counterexample:
    an ANCIENT identity-less completion (2026-01-01, provably before
    ``started_at``) and a genuinely POST-START identity-less
    completion (recorded after ``started_at``) -- even with an
    IDENTICAL body/status -- must NOT collapse into one group whose
    earliest record clears the whole thing historical. Content
    equality is not execution identity: each identity-less record is
    classified on its OWN recorded_at, so the post-start occurrence
    stays current-uncertain (``"unknown"``) regardless of the ancient
    one, and the child is never counted live from mtime alone."""

    transcript = tmp_path / "lead.jsonl"
    started_at = NOW - timedelta(minutes=10)
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                tool_use_id=None,
                timestamp="2026-01-01T00:00:00.000Z",
            ),
            notification_line_with_timestamp(
                "child-a",
                "completed",
                tool_use_id=None,
                timestamp="2026-09-07T11:55:00.000Z",  # started_at + 5m
            ),
        ],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=1))

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=started_at, tool_use_id=None
    )

    assert observation.status == "unknown"


def test_observe_lone_ancient_identity_less_notification_falls_through_to_live(
    tmp_path: Path,
) -> None:
    """The companion case: with ONLY the ancient identity-less
    notification (no later, independent one), it is genuinely
    historical -- ignored, and the child is classified from its own
    postdating, fresh subagent transcript: ``"live"``."""

    transcript = tmp_path / "lead.jsonl"
    started_at = NOW - timedelta(minutes=10)
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                tool_use_id=None,
                timestamp="2026-01-01T00:00:00.000Z",
            )
        ],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=1))

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=started_at, tool_use_id=None
    )

    assert observation.status == "live"


def test_observe_only_historical_notification_and_no_transcript_is_unattributable(
    tmp_path: Path,
) -> None:
    """Operator advisory (bef911b4 follow-up): a notification exists
    for this child, but it is proven HISTORICAL (ignored) and there is
    NO subagent transcript at all -- this is still PRESENT evidence
    (the child has been mentioned in this transcript before), never
    ``"no_artefacts"``. ``unknown_kind`` must be ``"unattributable"``,
    the kind an age-based legacy cleanup may never act on."""

    transcript = tmp_path / "lead.jsonl"
    started_at = NOW
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_old",
                timestamp="2026-01-01T00:00:00.000Z",  # strictly before start
            )
        ],
    )
    # No subagents directory / transcript file at all for this child.

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=started_at, tool_use_id=None
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "unattributable"


def test_observe_meta_json_with_no_transcript_is_unattributable(
    tmp_path: Path,
) -> None:
    """Operator advisory (bef911b4 follow-up): ``agent-<id>.meta.json``
    exists (the agent was spawned) but its sibling transcript file does
    not -- present evidence with no timing of its own, never
    ``"no_artefacts"``. The meta.json's own ``toolUseId`` is still
    carried onto the observation."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True)
    (subagents_dir / "agent-child-a.meta.json").write_text(
        '{"agentType": "general-purpose", "toolUseId": "toolu_meta"}'
    )
    # No ``agent-child-a.jsonl`` transcript file at all.

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=NOW, tool_use_id=None
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "unattributable"
    assert observation.tool_use_id == "toolu_meta"


def test_observe_true_no_artefacts_still_reports_no_artefacts_kind(
    tmp_path: Path,
) -> None:
    """The positive control: nothing at all -- no notification of any
    kind for this child, no transcript, no meta.json -- is the ONLY
    case ``unknown_kind`` is ``"no_artefacts"``, unaffected by this
    correction."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=NOW, tool_use_id=None
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "no_artefacts"
    assert observation.evidence == "no managed-child artefacts"


# --- Merger correction 0fdf2dad: a coexisting, unattributable group takes
# precedence over an apparently exact-current match found among OTHER
# groups for the same child. -------------------------------------------


@pytest.mark.parametrize(
    "conflict_timestamp",
    [
        None,  # missing entirely
        "not-a-timestamp",  # malformed
        "2026-09-07T12:00:00.000Z",  # equal to started_at (NOW)
        "2026-09-07T12:05:00.000Z",  # post-start
    ],
    ids=["missing", "malformed", "equal-to-start", "post-start"],
)
def test_observe_exact_match_with_coexisting_conflict_is_unattributable(
    tmp_path: Path, conflict_timestamp: str | None
) -> None:
    """A second, DIFFERENT-identity notification for the SAME child --
    whose own timing can never prove it historical (missing, malformed,
    equal-to, or after ``started_at``) -- coexists alongside a
    notification that exactly matches the current execution's own
    bound invocation id. Evaluating ALL groups before returning a
    terminal result means the conflicting group wins: ``"unknown"``/
    ``"unattributable"``, never the apparently exact ``"completed"``
    match, and the evidence text names both identities."""

    transcript = tmp_path / "lead.jsonl"
    lines = [
        notification_line_with_timestamp("child-a", "completed", "toolu_bound"),
    ]
    if conflict_timestamp is None:
        lines.append(
            notification_line_with_timestamp(
                "child-a", "completed", "toolu_conflict"
            )
        )
    else:
        lines.append(
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_conflict",
                timestamp=conflict_timestamp,
            )
        )
    write_transcript(transcript, lines)

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=1,
        started_at=NOW,
        tool_use_id="toolu_bound",
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "unattributable"
    assert observation.tool_use_id is None
    assert "toolu_bound" in observation.evidence
    assert "toolu_conflict" in observation.evidence


def test_observe_exact_match_alone_still_settles(tmp_path: Path) -> None:
    """Control: with NO coexisting conflicting group, the exact match
    settles exactly as before -- the correction above never blocks a
    genuine, uncontested completion."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [notification_line_with_timestamp("child-a", "completed", "toolu_bound")],
    )

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=1,
        started_at=NOW,
        tool_use_id="toolu_bound",
    )

    assert observation.status == "completed"
    assert observation.tool_use_id == "toolu_bound"


def test_observe_exact_match_with_coexisting_historical_group_still_settles(
    tmp_path: Path,
) -> None:
    """A coexisting group PROVEN historical (its earliest occurrence
    strictly before ``started_at``) never blocks: it is exactly as if
    it did not exist, per the prior round."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp("child-a", "completed", "toolu_bound"),
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_old",
                timestamp="2026-01-01T00:00:00.000Z",  # strictly before start
            ),
        ],
    )

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=1,
        started_at=NOW,
        tool_use_id="toolu_bound",
    )

    assert observation.status == "completed"
    assert observation.tool_use_id == "toolu_bound"


def test_observe_repeated_echo_of_the_exact_match_never_blocks_itself(
    tmp_path: Path,
) -> None:
    """Two records naming the SAME identity (an echo of the current
    execution's own terminal notification) are already merged into ONE
    group -- never treated as a coexisting conflict against itself."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_bound",
                timestamp="2026-09-07T11:00:00.000Z",
            ),
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_bound",
                timestamp="2026-09-07T11:00:01.000Z",
            ),
        ],
    )

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=1,
        started_at=NOW,
        tool_use_id="toolu_bound",
    )

    assert observation.status == "completed"
    assert observation.tool_use_id == "toolu_bound"


# --- Merger correction 0fdf2dad: an existing-but-unreadable transcript is
# present-but-unattributable, never indistinguishable from a genuinely
# absent one. -------------------------------------------------------------


def test_scan_notification_records_unreadable_file_returns_none(
    tmp_path: Path,
) -> None:
    """A directory in place of the transcript file raises
    ``IsADirectoryError`` (an ``OSError`` subclass) when read -- the
    scan is UNAVAILABLE (``None``), never the empty-but-successful
    ``{}`` a missing path produces."""

    transcript = tmp_path / "lead.jsonl"
    transcript.mkdir()

    assert scan_notification_records(transcript) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file permissions")
def test_scan_notification_records_permission_denied_returns_none(
    tmp_path: Path,
) -> None:
    """A ``chmod 000`` file raises ``PermissionError`` -- likewise
    ``None``, never ``{}``."""

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("irrelevant\n")
    transcript.chmod(0o000)
    try:
        assert scan_notification_records(transcript) is None
    finally:
        transcript.chmod(0o644)


def test_observe_unreadable_transcript_is_unattributable_not_no_artefacts(
    tmp_path: Path,
) -> None:
    """``ChildEvidence.observe`` maps an unreadable (but EXISTING)
    transcript to present-but-unattributable evidence -- never
    ``"no_artefacts"``, never settled, never counted live."""

    transcript = tmp_path / "lead.jsonl"
    transcript.mkdir()

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=NOW, tool_use_id=None
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "unattributable"
    assert "could not be read" in observation.evidence


def test_observe_malformed_timestamp_is_unknown_even_with_fresh_mtime(
    tmp_path: Path,
) -> None:
    """(point 2, kept and documented behaviour, not a defect): an
    unprovable notification -- here a real-id notification with no
    usable timestamp -- stays ``"unknown"`` even though the child's own
    subagent transcript mtime is fresh AND postdates the current
    execution's start (so it would otherwise read ``"live"``). The
    notification might genuinely be this execution's own completion;
    liveness evidence can never override an unprovable terminal
    notification."""

    transcript = tmp_path / "lead.jsonl"
    started_at = NOW - timedelta(minutes=10)
    write_transcript(
        transcript,
        [notification_line_with_timestamp("child-a", "completed", "toolu_x")],
    )
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    # Postdates started_at AND is well within stale_after -- would read
    # "live" if the unprovable notification did not take precedence.
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=1))

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=started_at, tool_use_id=None
    )

    assert observation.status == "unknown"


def test_observe_mtime_equal_to_started_at_does_not_postdate(
    tmp_path: Path,
) -> None:
    """(point 3, cosmetic; Merger correction bef911b4 P2) An mtime
    exactly equal to ``started_at`` does not strictly postdate it --
    ``"unknown"``/``"historical_artefact"``, never ``"inactive"``, with
    evidence text describing "does not postdate" rather than the
    inaccurate "predates" (it is equal, not earlier)."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    started_at = NOW - timedelta(minutes=5)
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, started_at)

    observation = _observe_with_current(
        transcript, "child-a", execution=1, started_at=started_at, tool_use_id=None
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "historical_artefact"
    assert "does not postdate" in observation.evidence


def test_observe_resume_race_never_settles_execution_4_from_execution_3_evidence(
    tmp_path: Path,
) -> None:
    """A resume race: execution 4 starts between two observations. The
    later observation, bound to execution 4, must never reuse
    execution 3's older evidence, and -- since execution 4 stays
    unbound -- even its OWN fresh notification (recorded after its own
    start) is current-uncertain, never a forged completion."""

    transcript = tmp_path / "lead.jsonl"
    exec3_started = datetime(2026, 9, 17, 4, 9, 3, tzinfo=UTC)
    exec4_started = datetime(2026, 9, 17, 4, 20, 0, tzinfo=UTC)
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_old",
                timestamp="2026-09-17T03:56:47.024Z",
            )
        ],
    )

    # First observation: execution 3 is current, unbound. The only
    # notification on the transcript is provably older than its own
    # started_at -- historical, ignored (no live/inactive artefact
    # exists yet either, so this stays unknown rather than settled).
    first = _observe_with_current(
        transcript,
        "child-a",
        execution=3,
        started_at=exec3_started,
        tool_use_id=None,
        now=exec3_started + timedelta(minutes=2),
    )
    assert first.status != "completed"

    # execution 4 starts later; its own fresh notification lands.
    write_transcript(
        transcript,
        [
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_old",
                timestamp="2026-09-17T03:56:47.024Z",
            ),
            notification_line_with_timestamp(
                "child-a",
                "completed",
                "toolu_new",
                timestamp="2026-09-17T04:25:00.000Z",
            ),
        ],
    )

    second = _observe_with_current(
        transcript,
        "child-a",
        execution=4,
        started_at=exec4_started,
        tool_use_id=None,
        now=exec4_started + timedelta(minutes=6),
    )

    # toolu_old (recorded 03:56:47, before exec4's own 04:20:00 start)
    # is historical for execution 4 too; toolu_new (recorded 04:25:00,
    # after exec4's start) is current-uncertain, never a settled
    # completion crossing the resume boundary.
    assert second.status == "unknown"
    assert second.tool_use_id is None


# --- point 4: transcript liveness must itself postdate the current
# execution's own start ------------------------------------------------


def test_observe_recent_mtime_predating_current_start_is_historical_not_inactive(
    tmp_path: Path,
) -> None:
    """(point 4; Merger correction bef911b4 P2) A subagent transcript
    mtime that is recent (within ``stale_after``) but PREDATES the
    current execution's own ``started_at`` is a leftover artefact from
    an EARLIER execution of the same child -- proof of history, never
    of THIS execution's liveness or its death. It must never be
    ``"inactive"`` (a caller settles that immediately, unconditionally)
    -- ``"unknown"`` with ``unknown_kind="historical_artefact"``, never
    mistaken for current liveness OR routed to age-based cleanup."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    started_at = NOW
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, started_at - timedelta(minutes=1))

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=2,
        started_at=started_at,
        tool_use_id=None,
        now=started_at + timedelta(minutes=2),
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "historical_artefact"


def test_observe_mtime_postdating_current_start_is_live(
    tmp_path: Path,
) -> None:
    """(point 4) A subagent transcript mtime that both postdates the
    current execution's own start AND is within ``stale_after`` counts
    as live -- the ordinary, unaffected case."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    started_at = NOW
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, started_at + timedelta(minutes=1))

    observation = _observe_with_current(
        transcript,
        "child-a",
        execution=2,
        started_at=started_at,
        tool_use_id=None,
        now=started_at + timedelta(minutes=2),
    )

    assert observation.status == "live"


def test_observe_current_none_transcript_liveness_is_unaffected_by_point_4(
    tmp_path: Path,
) -> None:
    """Legacy callers (``current=None``) never apply the postdate
    check -- mtime age alone still governs, exactly as before."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    subagent_jsonl = transcript.with_suffix("") / "subagents" / "agent-child-a.jsonl"
    touch_with_mtime(subagent_jsonl, NOW - timedelta(minutes=5))

    evidence = ChildEvidence.from_transcript(transcript)
    observation = evidence.observe(
        "child-a", now=NOW, stale_after=timedelta(hours=2)
    )

    assert observation.status == "live"


# --- INFRA-378: nested-parent evidence for a SUBAGENT-forked child -------
#
# A child forked by a SUBAGENT (spawnDepth > 1 in its own meta.json, which
# also names the forking agent's own id as parentAgentId) never posts its
# launch record or its terminal notification to the root transcript, or to
# anything else this session's own flat ``subagents_dir`` otherwise carries
# for it -- both live exclusively in the NESTED PARENT's own transcript.
#
# Correction 898f9f48 moved every id below to the producer's own canonical
# ``^[0-9a-f]{17}$`` syntax (verified against a live capture) -- the P3
# typed parser now REFUSES a non-canonical id like the previous
# "parent-a"/"child-a" placeholders outright.

NESTED_FIXTURES_DIR = Path(__file__).parent / "fixtures" / "nested_subagent_hooks"

PARENT_1 = "2b36b1024781cad5d"
PARENT_2 = "ecbe8d2ddd2b96ffb"
PARENT_A = "52687cf13e64f3cde"
PARENT_B = "41c89fc300967501d"
GHOST_PARENT = "0cc8be7ed1dffc25b"
CHILD_A = "c0b6884f5092f33f5"
SIBLING_CHILD = "567fda5d2b9bf54b2"
PARENT_FORK = "a1e4d026f183f65d6"
PARENT_EXPLORE = "133e8eb32b48ca213"
CHILD_FORK = "09b184a9aab0cbd02"
CHILD_EXPLORE = "2859e965a30528d9b"
SECOND_PARENT = "7841c81198149f466"
PARENT_USER_ISMETA = "5f2a1c9e8b34d0716"
CHILD_USER_ISMETA = "8d47b1e6f92a3c058"


def _nested_notification_line(
    task_id: str, status: str, tool_use_id: str, *, timestamp: str
) -> str:
    """The real NATIVE nested-parent terminal-receipt envelope (INFRA-378
    P4, verified live capture): ``type: "attachment"``, an
    ``attachment`` object of its own ``type: "queued_command"`` and
    ``commandMode: "task-notification"``, body in ``attachment.prompt``,
    timestamp both top-level and on the attachment itself. This is the
    ONLY envelope nested-parent notification scanning trusts -- unlike
    :func:`notification_line_with_timestamp`'s root-transcript
    ``queue-operation`` shape, which nested scanning now refuses."""

    body = (
        "<task-notification>\n"
        f"<task-id>{task_id}</task-id>\n"
        f"<tool-use-id>{tool_use_id}</tool-use-id>\n"
        f"<status>{status}</status>\n"
        "</task-notification>"
    )
    return json.dumps(
        {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "prompt": body,
                "commandMode": "task-notification",
                "timestamp": timestamp,
            },
            "timestamp": timestamp,
        }
    )


def test_nested_evidence_from_the_real_captured_fixture() -> None:
    """``tests/fixtures/nested_subagent_hooks`` mirrors the real, flat,
    on-disk shape (verified live, canonical ids): ``agent-<CHILD_FORK>
    .meta.json`` names ``parentAgentId: <PARENT_FORK>``, and ONLY
    ``agent-<PARENT_FORK>.jsonl`` (never a root transcript, never a
    file of the child's own) carries its launch record and its
    terminal ``<task-notification>``."""

    evidence = ChildEvidence(transcript_path=None, subagents_dir=NESTED_FIXTURES_DIR)

    claim = evidence._resolve_nested_claim(CHILD_FORK)
    assert claim is not None
    assert claim.status == "claimed"
    assert claim.parent_agent_id == PARENT_FORK
    assert claim.tool_use_id == "toolu_019gaiY4o7iBw7DG4NXqQykH"

    resolved = evidence.nested_evidence([CHILD_FORK])
    assert resolved.launch_bindings == {
        CHILD_FORK: frozenset({"toolu_019gaiY4o7iBw7DG4NXqQykH"})
    }
    assert resolved.notification_bindings == {
        CHILD_FORK: frozenset({"toolu_019gaiY4o7iBw7DG4NXqQykH"})
    }
    assert resolved.ambiguous == {}


def test_nested_evidence_explore_child_without_isfork_binds_and_settles() -> None:
    """INFRA-378 P3: a genuine captured ``Explore``-type nested child
    carries NO ``isFork`` key at all (verified live capture) -- the
    typed parser's ``isFork`` invariant is "absent or exactly True",
    never "must be present and true", so this real shape still binds
    and settles exactly like the fork-type sibling above."""

    evidence = ChildEvidence(transcript_path=None, subagents_dir=NESTED_FIXTURES_DIR)

    claim = evidence._resolve_nested_claim(CHILD_EXPLORE)
    assert claim is not None
    assert claim.status == "claimed"
    assert claim.parent_agent_id == PARENT_EXPLORE

    resolved = evidence.nested_evidence([CHILD_EXPLORE])
    assert CHILD_EXPLORE in resolved.launch_bindings
    assert CHILD_EXPLORE in resolved.notification_bindings
    assert resolved.ambiguous == {}


def test_nested_evidence_from_the_real_captured_user_ismeta_fixture() -> None:
    """INFRA-378 P4 second-envelope correction: a real captured second
    genuine native envelope -- ``type: "user"``, ``isMeta: true``,
    ``origin.kind: "task-notification"``, notification body as a plain
    string in ``message.content`` -- also binds and settles, exactly
    like the ``attachment``/``queued_command`` envelope above.
    ``agent-<CHILD_USER_ISMETA>.meta.json`` names ``parentAgentId:
    <PARENT_USER_ISMETA>``, and ONLY
    ``agent-<PARENT_USER_ISMETA>.jsonl`` carries its launch record and
    its terminal notification, in this OTHER envelope shape."""

    evidence = ChildEvidence(transcript_path=None, subagents_dir=NESTED_FIXTURES_DIR)

    claim = evidence._resolve_nested_claim(CHILD_USER_ISMETA)
    assert claim is not None
    assert claim.status == "claimed"
    assert claim.parent_agent_id == PARENT_USER_ISMETA
    assert claim.tool_use_id == "toolu_01NestedIsMetaChild002"

    resolved = evidence.nested_evidence([CHILD_USER_ISMETA])
    assert resolved.launch_bindings == {
        CHILD_USER_ISMETA: frozenset({"toolu_01NestedIsMetaChild002"})
    }
    assert resolved.notification_bindings == {
        CHILD_USER_ISMETA: frozenset({"toolu_01NestedIsMetaChild002"})
    }
    assert resolved.ambiguous == {}


# INFRA-378 correction 0c0b1589 (P1): a distinct sentinel for "the
# ``isFork`` key is genuinely ABSENT from the document", so a test can
# still ask for an explicit JSON ``null`` (``is_fork=None``) without it
# being conflated with omission the way the old ``is None`` check did.
_ISFORK_ABSENT = object()


def _write_nested_child_meta(
    subagents_dir: Path,
    child_id: str,
    *,
    parent: object,
    tool_use_id: str,
    spawn_depth: object = 2,
    is_fork: object = True,
) -> None:
    payload: dict[str, object] = {
        "agentType": "fork",
        "toolUseId": tool_use_id,
        "parentAgentId": parent,
        "spawnDepth": spawn_depth,
    }
    if is_fork is not _ISFORK_ABSENT:
        payload["isFork"] = is_fork
    _write_meta(subagents_dir / f"agent-{child_id}.meta.json", payload)


def _write_parent_meta(subagents_dir: Path, parent_id: str) -> None:
    _write_meta(
        subagents_dir / f"agent-{parent_id}.meta.json",
        {
            "agentType": "general-purpose",
            "toolUseId": f"toolu_{parent_id}",
            "spawnDepth": 1,
        },
    )


def test_resolve_nested_claim_no_parent_agent_id_is_none(tmp_path: Path) -> None:
    """An ordinary (unnested) child -- no ``parentAgentId`` at all --
    is completely unaffected: ``None``, never a :class:`NestedClaim`."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    subagents_dir = transcript.with_suffix("") / "subagents"
    _write_meta(
        subagents_dir / f"agent-{CHILD_A}.meta.json",
        {"agentType": "general-purpose", "toolUseId": "toolu_x", "spawnDepth": 1},
    )
    evidence = ChildEvidence.from_transcript(transcript)

    assert evidence._resolve_nested_claim(CHILD_A) is None
    assert evidence.nested_evidence([CHILD_A]) == evidence.nested_evidence([])


def test_resolve_nested_claim_missing_parent_transcript_is_unknown(
    tmp_path: Path,
) -> None:
    subagents_dir = tmp_path / "subagents"
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=GHOST_PARENT, tool_use_id="toolu_a"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "unknown"
    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}
    assert resolved.ambiguous == {}


def test_resolve_nested_claim_meta_tool_use_id_not_found_is_unknown(
    tmp_path: Path,
) -> None:
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [launch_result_line(CHILD_A, "toolu_unexpected")],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_expected"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "unknown"
    assert claim.parent_agent_id == PARENT_A
    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}


def test_resolve_nested_claim_two_parents_is_ambiguous(tmp_path: Path) -> None:
    """Two DISTINCT declared nested-parent transcripts each evidence a
    launch of the SAME child id -- conservative evidence, never
    guessed between."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    _write_parent_meta(subagents_dir, PARENT_B)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [launch_result_line(CHILD_A, "toolu_via_a")],
    )
    write_transcript(
        subagents_dir / f"agent-{PARENT_B}.jsonl",
        [launch_result_line(CHILD_A, "toolu_via_b")],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_via_a"
    )
    # A genuine sibling declaring PARENT_B, so PARENT_B is itself a
    # DECLARED nested parent -- the real-world shape of the ambiguity
    # (not merely an unrelated transcript nobody claims as a parent).
    _write_nested_child_meta(
        subagents_dir, SIBLING_CHILD, parent=PARENT_B, tool_use_id="toolu_sibling"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "ambiguous"
    assert claim.conflicting_tool_use_ids == frozenset({"toolu_via_a", "toolu_via_b"})
    assert claim.conflicting_parent_ids == frozenset({PARENT_A, PARENT_B})
    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}
    assert resolved.ambiguous == {
        CHILD_A: frozenset({"toolu_via_a", "toolu_via_b"})
    }
    assert resolved.ambiguous_parent_ids == {
        CHILD_A: frozenset({PARENT_A, PARENT_B})
    }


def test_resolve_nested_claim_undeclared_second_parent_is_ambiguous(
    tmp_path: Path,
) -> None:
    """INFRA-378 correction 898f9f48 (P1): the declared parent's launch
    is exact, but a SECOND, genuinely independent agent transcript ALSO
    launches this same child id -- and NO sibling declares that second
    agent as anyone's parent. The complete, bounded inventory (every
    canonical ``agent-*.jsonl`` directly under ``subagents_dir``, not
    only ids some sibling's meta.json names) must still discover it and
    hold ambiguous -- the exact gap the correction's evidence
    describes: a foreign, undeclared parent must never be invisible."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [launch_result_line(CHILD_A, "toolu_declared")],
    )
    # SECOND_PARENT is a genuine transcript in the flat directory, but
    # NO meta.json anywhere declares it as anyone's parent.
    write_transcript(
        subagents_dir / f"agent-{SECOND_PARENT}.jsonl",
        [launch_result_line(CHILD_A, "toolu_foreign")],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_declared"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "ambiguous"
    assert claim.conflicting_parent_ids == frozenset({PARENT_A, SECOND_PARENT})
    assert claim.conflicting_tool_use_ids == frozenset(
        {"toolu_declared", "toolu_foreign"}
    )

    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}


def test_resolve_nested_claim_two_launch_ids_from_declared_parent_is_ambiguous(
    tmp_path: Path,
) -> None:
    """INFRA-378 correction 898f9f48 (P1): the declared parent launches
    the SAME child with TWO distinct tool_use_ids, one of which
    matches the child's own meta ``toolUseId`` exactly. Exact SINGLETON
    identity is required, never mere membership -- this is
    contradictory launch evidence, held ambiguous, never silently
    resolved by picking the one that happens to match."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [
            launch_result_line(CHILD_A, "toolu_expected"),
            launch_result_line(CHILD_A, "toolu_extra"),
        ],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_expected"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "ambiguous"
    assert claim.conflicting_tool_use_ids == frozenset(
        {"toolu_expected", "toolu_extra"}
    )
    assert claim.conflicting_parent_ids == frozenset({PARENT_A})

    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}
    assert resolved.ambiguous == {
        CHILD_A: frozenset({"toolu_expected", "toolu_extra"})
    }


def test_observe_nested_notification_settles_once_bound(tmp_path: Path) -> None:
    """Once a nested child's row is bound to the exact tool_use_id its
    own meta.json and its nested parent's launch record agree on,
    ``observe`` finds the SAME parent transcript's terminal
    notification and settles it -- exactly as it would for an ordinary
    root-transcript notification."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [
            launch_result_line(CHILD_A, "toolu_nested"),
            _nested_notification_line(
                CHILD_A,
                "completed",
                "toolu_nested",
                timestamp="2026-09-07T11:55:00.000Z",
            ),
        ],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_nested"
    )

    bound = _observe_with_current(
        transcript,
        CHILD_A,
        execution=1,
        started_at=NOW - timedelta(minutes=30),
        tool_use_id="toolu_nested",
    )
    assert bound.status == "completed"
    assert bound.tool_use_id == "toolu_nested"

    unbound = _observe_with_current(
        transcript,
        CHILD_A,
        execution=1,
        started_at=NOW - timedelta(minutes=30),
        tool_use_id=None,
    )
    assert unbound.status == "unknown"
    assert unbound.unknown_kind == "unattributable"


def test_observe_nested_historical_notification_falls_through_after_resume(
    tmp_path: Path,
) -> None:
    """A nested child's OLD (execution 1) notification recorded before
    the CURRENT (resumed) execution's own start is historical -- it
    never settles the new execution, exactly like a root-transcript
    notification."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [
            launch_result_line(CHILD_A, "toolu_exec1"),
            _nested_notification_line(
                CHILD_A,
                "completed",
                "toolu_exec1",
                timestamp="2026-09-07T10:00:00.000Z",
            ),
        ],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_exec1"
    )
    evidence = ChildEvidence.from_transcript(transcript)

    observation = evidence.observe(
        CHILD_A,
        now=NOW,
        stale_after=timedelta(hours=2),
        current=CurrentExecution(
            execution=2, started_at=NOW - timedelta(minutes=10), tool_use_id=None
        ),
    )

    assert observation.status != "completed"


# --- INFRA-378 pre-submission critique (git diff b285b90 HEAD) ---


def test_resolve_nested_claim_claim_by_non_declared_parent_is_unknown(
    tmp_path: Path,
) -> None:
    """Finding 1: the child declares PARENT_A as its own
    ``parentAgentId``. PARENT_A's transcript never launches it, but
    PARENT_B's transcript launches it with the EXACT toolUseId the
    child's own meta.json names. Required: ``"claimed"`` only when the
    single claiming parent EQUALS the child's own declared
    ``parentAgentId`` -- a claim by a different parent is a hold
    (``"unknown"``, parent mismatch), zero adoption, however exact the
    toolUseId match."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    _write_parent_meta(subagents_dir, PARENT_B)
    # PARENT_A's transcript exists but launches nothing for CHILD_A.
    write_transcript(subagents_dir / f"agent-{PARENT_A}.jsonl", [])
    # PARENT_B's transcript launches CHILD_A with the EXACT toolUseId
    # CHILD_A's own meta.json declares.
    write_transcript(
        subagents_dir / f"agent-{PARENT_B}.jsonl",
        [launch_result_line(CHILD_A, "toolu_declared")],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_declared"
    )
    # A genuine sibling declaring PARENT_B, so PARENT_B is itself a
    # DECLARED nested parent -- the real-world shape (not merely an
    # unrelated transcript nobody claims as a parent).
    _write_nested_child_meta(
        subagents_dir, SIBLING_CHILD, parent=PARENT_B, tool_use_id="toolu_sibling"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "unknown"
    assert claim.parent_agent_id == PARENT_A
    assert claim.reason is not None
    assert PARENT_A in claim.reason
    assert PARENT_B in claim.reason

    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}
    assert resolved.ambiguous == {}


def test_resolve_nested_claim_notification_without_launch_is_unknown(
    tmp_path: Path,
) -> None:
    """Finding 3 (a): the nested parent's transcript carries the
    TERMINAL notification for this child's exact toolUseId but NO
    launch (``tool_result``) record at all. A notification alone never
    proves a launch happened -- ``"unknown"``, and neither binding map
    gets anything."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [
            _nested_notification_line(
                CHILD_A,
                "completed",
                "toolu_expected",
                timestamp="2026-09-07T11:55:00.000Z",
            )
        ],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_expected"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "unknown"
    assert claim.parent_agent_id == PARENT_A

    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}
    assert resolved.ambiguous == {}


def test_resolve_nested_claim_notification_before_launch_still_claims(
    tmp_path: Path,
) -> None:
    """Finding 3 (b): the terminal notification appearing BEFORE the
    launch (``tool_result``) record in the SAME nested-parent
    transcript still resolves ``"claimed"`` -- :func:`scan_launch_results`
    and :func:`scan_notification_invocations` each scan the whole file
    independently of line order."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [
            _nested_notification_line(
                CHILD_A,
                "completed",
                "toolu_nested",
                timestamp="2026-09-07T11:55:00.000Z",
            ),
            launch_result_line(CHILD_A, "toolu_nested"),
        ],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_nested"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)
    assert claim is not None
    assert claim.status == "claimed"
    assert claim.parent_agent_id == PARENT_A
    assert claim.tool_use_id == "toolu_nested"

    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {CHILD_A: frozenset({"toolu_nested"})}
    assert resolved.notification_bindings == {
        CHILD_A: frozenset({"toolu_nested"})
    }
    assert resolved.ambiguous == {}


# --- INFRA-378 correction 898f9f48: P2 (settlement fence), P3 (typed
# metadata parser, direct-child paths) and P4 (native-envelope-only
# nested notifications) -----------------------------------------------


def test_observe_ambiguous_nested_claim_fences_even_with_fresh_own_transcript(
    tmp_path: Path,
) -> None:
    """Correction 898f9f48 (P2): a declared-but-AMBIGUOUS nested claim
    must NEVER fall through to this child's OWN subagent transcript
    mtime -- that transcript exists and updates for a nested child
    exactly like any other. Even with a transcript mtime freshly
    POSTDATING the current execution's own start (evidence that would
    otherwise read ``"live"``), the ambiguous nested claim must fence
    ``observe`` to unknown/unattributable immediately."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    _write_parent_meta(subagents_dir, PARENT_B)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [launch_result_line(CHILD_A, "toolu_via_a")],
    )
    write_transcript(
        subagents_dir / f"agent-{PARENT_B}.jsonl",
        [launch_result_line(CHILD_A, "toolu_via_b")],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_via_a"
    )
    _write_nested_child_meta(
        subagents_dir, SIBLING_CHILD, parent=PARENT_B, tool_use_id="toolu_sibling"
    )
    started_at = NOW - timedelta(minutes=30)
    touch_with_mtime(
        subagents_dir / f"agent-{CHILD_A}.jsonl", started_at + timedelta(minutes=5)
    )

    observation = _observe_with_current(
        transcript,
        CHILD_A,
        execution=1,
        started_at=started_at,
        tool_use_id=None,
    )

    assert observation.status == "unknown"
    assert observation.unknown_kind == "unattributable"


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"spawn_depth": 1}, id="spawn-depth-1"),
        pytest.param({"is_fork": False}, id="is-fork-false"),
        pytest.param({"is_fork": "true"}, id="is-fork-non-bool"),
        pytest.param({"is_fork": None}, id="is-fork-explicit-null"),
        pytest.param({"parent": "not-hex-zzzzzzzzz"}, id="invalid-chars"),
        pytest.param({"parent": "a/b/../etc/passwd12"}, id="separators-and-dots"),
        pytest.param({"parent": "/etc/passwd0000000"}, id="absolute-path"),
        pytest.param({"parent": f" {PARENT_A}"}, id="whitespace-padded-canonical"),
        pytest.param({"parent": 12345}, id="non-string-parent"),
        pytest.param({"parent": None}, id="explicit-null-parent"),
    ],
)
def test_resolve_nested_claim_invalid_metadata_holds_unknown(
    tmp_path: Path, overrides: dict[str, object]
) -> None:
    """INFRA-378 P3/P1 (correction 0c0b1589 tightens the parser
    further): metadata that DECLARES nesting (the ``parentAgentId`` key
    is PRESENT) but fails the producer's own required invariants --
    ``spawnDepth`` not an int > 1, ``isFork`` present and not exactly
    ``True`` (including an explicit JSON ``null``), or
    ``parentAgentId`` blank, non-string, whitespace-padded, or failing
    the canonical ``^[0-9a-f]{17}$`` syntax (including separators, dot
    segments, and absolute paths -- never trimmed or normalized first)
    -- holds unknown, and the invalid value is NEVER used to construct
    or read a path (any such path would raise if ever attempted, since
    none of these ids name a real file)."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    kwargs: dict[str, object] = {
        "parent": PARENT_A,
        "tool_use_id": "toolu_x",
    }
    kwargs.update(overrides)
    _write_nested_child_meta(subagents_dir, CHILD_A, **kwargs)  # type: ignore[arg-type]
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)

    assert claim is not None
    assert claim.status == "unknown"
    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}
    assert resolved.ambiguous == {}


def test_resolve_nested_claim_blank_parent_id_holds_unknown(tmp_path: Path) -> None:
    """INFRA-378 correction 0c0b1589 (P1): a PRESENT but BLANK
    ``parentAgentId`` is invalid-nested metadata, never treated like a
    genuinely ABSENT key -- it holds unknown/unattributable exactly
    like any other malformed declaration, and the blank value is never
    silently promoted to "ordinary". (This replaces the prior
    ``..._is_none`` expectation the bound correction found incorrect:
    a declared-but-unreadable identity must never resolve as if
    nothing were declared at all.)"""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent="   ", tool_use_id="toolu_x"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)

    assert claim is not None
    assert claim.status == "unknown"
    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}
    assert resolved.notification_bindings == {}
    assert resolved.ambiguous == {}


def test_resolve_nested_claim_symlink_escape_is_refused(tmp_path: Path) -> None:
    """INFRA-378 P3: ``parentAgentId`` is a canonical-looking id, but
    the file ``agent-<id>.jsonl`` under ``subagents_dir`` is a SYMLINK
    resolving OUTSIDE ``subagents_dir`` -- refused outright (unknown
    hold), even though the outside file genuinely launches this child
    with the exact expected toolUseId. ``realpath(strict=True)``
    beneath the exact ``subagents_dir`` is verified before anything is
    ever read from it."""

    outside = tmp_path / "outside.jsonl"
    write_transcript(outside, [launch_result_line(CHILD_A, "toolu_x")])
    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    (subagents_dir / f"agent-{PARENT_A}.jsonl").symlink_to(outside)
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_x"
    )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    claim = evidence._resolve_nested_claim(CHILD_A)

    assert claim is not None
    assert claim.status == "unknown"
    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.launch_bindings == {}


@pytest.mark.parametrize(
    "noisy_line",
    [
        pytest.param(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "<task-notification><task-id>"
                                    + CHILD_A
                                    + "</task-id><tool-use-id>toolu_nested"
                                    "</tool-use-id><status>completed</status>"
                                    "</task-notification>"
                                ),
                            }
                        ]
                    },
                }
            ),
            id="assistant-text",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": "toolu_unrelated",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            "<task-notification><task-id>"
                                            + CHILD_A
                                            + "</task-id><tool-use-id>"
                                            "toolu_nested</tool-use-id>"
                                            "<status>completed</status>"
                                            "</task-notification>"
                                        ),
                                    }
                                ],
                            }
                        ]
                    },
                }
            ),
            id="tool-result-block",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": (
                            "quoting for reference: <task-notification>"
                            "<task-id>" + CHILD_A + "</task-id>"
                            "<tool-use-id>toolu_nested</tool-use-id>"
                            "<status>completed</status></task-notification>"
                        ),
                    },
                }
            ),
            id="quoted-user-prose",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "attachment",
                    "attachment": {
                        "type": "queued_command",
                        "commandMode": "some-other-mode",
                        "prompt": (
                            "<task-notification><task-id>" + CHILD_A + "</task-id>"
                            "<tool-use-id>toolu_nested</tool-use-id>"
                            "<status>completed</status></task-notification>"
                        ),
                    },
                }
            ),
            id="attachment-wrong-command-mode",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": (
                            "[SYSTEM NOTIFICATION - NOT USER INPUT]\n"
                            "<task-notification><task-id>" + CHILD_A + "</task-id>"
                            "<tool-use-id>toolu_nested</tool-use-id>"
                            "<status>completed</status></task-notification>"
                        ),
                    },
                }
            ),
            id="user-ismeta-and-origin-both-absent",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": (
                            "[SYSTEM NOTIFICATION - NOT USER INPUT]\n"
                            "<task-notification><task-id>" + CHILD_A + "</task-id>"
                            "<tool-use-id>toolu_nested</tool-use-id>"
                            "<status>completed</status></task-notification>"
                        ),
                    },
                    "isMeta": True,
                }
            ),
            id="user-ismeta-true-but-origin-kind-absent",
        ),
        pytest.param(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "role": "user",
                        "content": (
                            "[SYSTEM NOTIFICATION - NOT USER INPUT]\n"
                            "<task-notification><task-id>" + CHILD_A + "</task-id>"
                            "<tool-use-id>toolu_nested</tool-use-id>"
                            "<status>completed</status></task-notification>"
                        ),
                    },
                    "origin": {"kind": "task-notification"},
                }
            ),
            id="user-origin-kind-present-but-ismeta-absent",
        ),
    ],
)
def test_nested_notification_noise_envelopes_never_bind_or_settle(
    tmp_path: Path, noisy_line: str
) -> None:
    """INFRA-378 P4: assistant text, a ``tool_result`` block, quoted
    user prose, an ``attachment`` with a DIFFERENT ``commandMode``, and
    a ``user``/``isMeta`` record missing ``isMeta`` and/or
    ``origin.kind: "task-notification"`` each contain the exact literal
    tag text for this child -- and each contributes NOTHING: no
    binding, no settlement, through the real
    nested reconciliation path (``_resolve_nested_claim``/
    ``nested_evidence``/``observe``)."""

    transcript = tmp_path / "lead.jsonl"
    write_transcript(transcript, [])
    subagents_dir = transcript.with_suffix("") / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [launch_result_line(CHILD_A, "toolu_nested"), noisy_line],
    )
    _write_nested_child_meta(
        subagents_dir, CHILD_A, parent=PARENT_A, tool_use_id="toolu_nested"
    )

    observation = _observe_with_current(
        transcript,
        CHILD_A,
        execution=1,
        started_at=NOW - timedelta(minutes=30),
        tool_use_id="toolu_nested",
    )

    assert observation.status != "completed"
    assert observation.status != "failed"

    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)
    resolved = evidence.nested_evidence([CHILD_A])
    assert resolved.notification_bindings == {}


def test_snapshot_reads_shared_parent_transcript_once_across_children(
    tmp_path: Path,
) -> None:
    """INFRA-378 P5: five children forked by the SAME nested parent
    resolve from ONE ``snapshot`` batch without re-reading that
    parent's transcript once per child."""

    subagents_dir = tmp_path / "subagents"
    subagents_dir.mkdir(parents=True)
    _write_parent_meta(subagents_dir, PARENT_A)
    child_ids = [f"{PARENT_A[:-1]}{digit}" for digit in "01234"]
    write_transcript(
        subagents_dir / f"agent-{PARENT_A}.jsonl",
        [
            launch_result_line(child_id, f"toolu_{i}")
            for i, child_id in enumerate(child_ids)
        ],
    )
    for i, child_id in enumerate(child_ids):
        _write_nested_child_meta(
            subagents_dir, child_id, parent=PARENT_A, tool_use_id=f"toolu_{i}"
        )
    evidence = ChildEvidence(transcript_path=None, subagents_dir=subagents_dir)

    import hermes_orchestrator.child_evidence as ce_module

    calls: list[Path] = []
    original = ce_module._read_text
    original_lines = ce_module._iter_lines

    def _spy(path: Path) -> str:
        calls.append(path)
        return original(path)

    def _lines_spy(  # type: ignore[no-untyped-def]
        path: Path, needles: tuple[bytes, ...] = ()
    ):
        # INFRA-612: transcripts stream through ``_iter_lines``.
        calls.append(path)
        return original_lines(path, needles)

    ce_module._read_text = _spy  # type: ignore[assignment]
    ce_module._iter_lines = _lines_spy  # type: ignore[assignment]
    try:
        snap = evidence.snapshot(child_ids)
        resolved = snap.nested_evidence(child_ids)
    finally:
        ce_module._read_text = original  # type: ignore[assignment]
        ce_module._iter_lines = original_lines  # type: ignore[assignment]

    assert len(resolved.launch_bindings) == 5
    parent_reads = [c for c in calls if c.name == f"agent-{PARENT_A}.jsonl"]
    assert len(parent_reads) == 1
