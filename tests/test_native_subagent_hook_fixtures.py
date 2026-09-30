"""Fixture-shape tests for the INFRA-359 native subagent hook capture.

These tests make no assumptions about the Hermes database or runtime; they
only assert facts about the *fixture files* captured from a real, isolated
`claude` 2.1.273 session (see docs/infra-359-native-hook-capture.md for the
exact commands and full event table). The fixtures live in
tests/fixtures/native_subagent_hooks/:

- hooks.jsonl: one JSON object per line, `{hook, at, payload}`, for every
  PreToolUse (matcher "Agent|SendMessage"), SubagentStart and SubagentStop
  hook invocation observed during the capture session.
- parent_transcript_excerpt.jsonl: the lines of the parent session's own
  transcript that carry `toolUseResult`, `tool_result`, or a
  `<task-notification>` block.
- agent-<id>.meta.json: the persisted per-agent metadata file Claude Code
  writes once, at first spawn.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "native_subagent_hooks"


def _load_jsonl(path: Path) -> list[dict[str, Any]]:
    records = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def _hooks() -> list[dict[str, Any]]:
    return _load_jsonl(FIXTURE_DIR / "hooks.jsonl")


def _subagent_stop_records() -> list[dict[str, Any]]:
    return [r["payload"] for r in _hooks() if r["hook"] == "SubagentStop"]


def _subagent_start_records() -> list[dict[str, Any]]:
    return [r["payload"] for r in _hooks() if r["hook"] == "SubagentStart"]


def _executions() -> list[dict[str, Any]]:
    """Group the flat hook log into per-execution records.

    Each execution is the PreToolUse call (Agent or SendMessage) that woke
    the agent, paired with the SubagentStart/SubagentStop that followed it.
    The hooks.jsonl log is append-only and, in this capture, strictly
    sequential (no concurrent agents), so a PreToolUse is always
    immediately followed by the SubagentStart/SubagentStop it caused.
    """
    executions: list[dict[str, Any]] = []
    pending_tool_use_id: str | None = None
    pending_tool_name: str | None = None
    current: dict[str, Any] | None = None

    for record in _hooks():
        hook = record["hook"]
        payload = record["payload"]
        if hook == "PreToolUse":
            pending_tool_use_id = payload["tool_use_id"]
            pending_tool_name = payload["tool_name"]
        elif hook == "SubagentStart":
            current = {
                "agent_id": payload["agent_id"],
                "agent_type": payload["agent_type"],
                "invoking_tool_use_id": pending_tool_use_id,
                "invoking_tool_name": pending_tool_name,
            }
        elif hook == "SubagentStop":
            assert current is not None, "SubagentStop with no prior SubagentStart"
            assert current["agent_id"] == payload["agent_id"]
            current["stop_payload"] = payload
            executions.append(current)
            current = None

    return executions


def test_fixture_files_exist() -> None:
    assert (FIXTURE_DIR / "hooks.jsonl").is_file()
    assert (FIXTURE_DIR / "parent_transcript_excerpt.jsonl").is_file()
    metas = list(FIXTURE_DIR.glob("agent-*.meta.json"))
    assert len(metas) == 1


def test_capture_recorded_a_start_a_stop_and_a_resume() -> None:
    hooks = _hooks()
    names = [r["hook"] for r in hooks]
    assert names.count("SubagentStart") == 2
    assert names.count("SubagentStop") == 2
    assert names.count("PreToolUse") == 2
    # First invocation launches a fresh agent; second resumes it.
    pretool_names = [
        r["payload"]["tool_name"] for r in hooks if r["hook"] == "PreToolUse"
    ]
    assert pretool_names == ["Agent", "SendMessage"]


def test_subagent_start_has_agent_id_and_no_tool_use_id() -> None:
    for payload in _subagent_start_records():
        assert "agent_id" in payload
        assert isinstance(payload["agent_id"], str) and payload["agent_id"]
        # SubagentStart fires before the agent does anything, so there is no
        # tool_use_id to report at this point either.
        assert "tool_use_id" not in payload


def test_subagent_stop_has_agent_id_but_observed_no_tool_use_id() -> None:
    """Documents the observed absence of `tool_use_id` on SubagentStop.

    In this capture (claude 2.1.273), every SubagentStop payload carries
    `agent_id` but never a `tool_use_id` field. The tool_use_id that
    *invoked* that execution is only observable on the paired PreToolUse
    hook (see test_tool_use_id_per_execution_is_only_on_pretooluse below)
    or, for the async resume path, on the parent transcript's
    <task-notification> block (see
    test_parent_transcript_task_notification_matches_hook_ids).
    """
    stops = _subagent_stop_records()
    assert len(stops) == 2
    for payload in stops:
        assert "agent_id" in payload
        assert isinstance(payload["agent_id"], str) and payload["agent_id"]
        assert "tool_use_id" not in payload, (
            "SubagentStop unexpectedly carries tool_use_id; update this "
            "fixture/test and docs/infra-359-native-hook-capture.md"
        )
        # Fields SubagentStop *does* carry in this build:
        for key in (
            "agent_type",
            "stop_hook_active",
            "agent_transcript_path",
            "last_assistant_message",
        ):
            assert key in payload


def test_resumed_agent_id_appears_in_at_least_two_subagent_start_records() -> None:
    agent_ids = [payload["agent_id"] for payload in _subagent_start_records()]
    counts = Counter(agent_ids)
    resumed = [agent_id for agent_id, n in counts.items() if n >= 2]
    assert resumed, "expected a resume to fire SubagentStart a second time"
    assert counts[resumed[0]] == 2


def test_tool_use_id_per_execution_is_only_on_pretooluse_and_is_distinct() -> None:
    """The tool_use_id that invoked each execution of one agent_id differs.

    SubagentStop never carries tool_use_id (see the test above), but the
    PreToolUse hook immediately preceding each SubagentStart does, and that
    id is distinct for the initial spawn (Agent tool_use_id) versus the
    resume (SendMessage tool_use_id) even though agent_id is identical.
    """
    executions = _executions()
    assert len(executions) == 2

    by_agent: dict[str, list[str]] = {}
    for execution in executions:
        by_agent.setdefault(execution["agent_id"], []).append(
            execution["invoking_tool_use_id"]
        )

    for agent_id, tool_use_ids in by_agent.items():
        assert all(tool_use_ids), f"missing invoking tool_use_id for {agent_id}"
        assert len(set(tool_use_ids)) == len(tool_use_ids), (
            f"expected distinct invoking tool_use_ids per execution for "
            f"{agent_id}, got {tool_use_ids}"
        )

    resumed_tool_use_ids = next(
        ids for ids in by_agent.values() if len(ids) == 2
    )
    assert len(resumed_tool_use_ids) == 2


def test_parent_transcript_task_notification_matches_hook_ids() -> None:
    """The resume's task-notification names the same agent_id/tool_use_id
    pair that hooks.jsonl recorded for the resuming SendMessage call."""
    hooks = _hooks()
    resume_pretooluse = next(
        r["payload"]
        for r in hooks
        if r["hook"] == "PreToolUse" and r["payload"]["tool_name"] == "SendMessage"
    )
    resume_start = next(
        r["payload"] for r in hooks if r["hook"] == "SubagentStart"
    )
    resumed_agent_id = [
        r["payload"]["agent_id"]
        for r in hooks
        if r["hook"] == "SubagentStart"
    ][-1]
    resume_tool_use_id = resume_pretooluse["tool_use_id"]
    assert resume_start["agent_id"]  # sanity: fixture has agent_id at all

    transcript = _load_jsonl(FIXTURE_DIR / "parent_transcript_excerpt.jsonl")
    notification_bodies = []
    for record in transcript:
        message = record.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str) and "<task-notification>" in content:
            notification_bodies.append(content)
        queue_content = record.get("content")
        if (
            record.get("type") == "queue-operation"
            and isinstance(queue_content, str)
            and "<task-notification>" in queue_content
        ):
            notification_bodies.append(queue_content)

    assert notification_bodies, "expected at least one <task-notification> block"
    for body in notification_bodies:
        assert f"<task-id>{resumed_agent_id}</task-id>" in body
        assert f"<tool-use-id>{resume_tool_use_id}</tool-use-id>" in body

    # The SendMessage tool_result itself (the synchronous ack, distinct
    # from the later async task-notification) also names the same agent_id.
    tool_result_acks = [
        record
        for record in transcript
        if record.get("toolUseResult", {}).get("resumedAgentId") == resumed_agent_id
    ]
    assert tool_result_acks


def test_agent_meta_json_records_the_initial_spawn_tool_use_id() -> None:
    """meta.json is written once, at first spawn, and is not rewritten on
    resume: its toolUseId matches the *initial* Agent call, not the later
    SendMessage resume call."""
    (meta_path,) = FIXTURE_DIR.glob("agent-*.meta.json")
    meta = json.loads(meta_path.read_text())

    hooks = _hooks()
    initial_pretooluse = next(
        r["payload"]
        for r in hooks
        if r["hook"] == "PreToolUse" and r["payload"]["tool_name"] == "Agent"
    )
    assert meta["toolUseId"] == initial_pretooluse["tool_use_id"]

    resume_pretooluse = next(
        r["payload"]
        for r in hooks
        if r["hook"] == "PreToolUse" and r["payload"]["tool_name"] == "SendMessage"
    )
    assert meta["toolUseId"] != resume_pretooluse["tool_use_id"]
