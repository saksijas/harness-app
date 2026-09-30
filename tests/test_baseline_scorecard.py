"""Native-agent baseline scorecard tests (INFRA-305).

Covers the two evidence sources :mod:`hermes_orchestrator.baseline_scorecard`
reuses: transcript JSONL usage accounting (dedupe-by-requestId,
tolerant-of-malformed-lines, child-transcript discovery, missing/
unreadable/partial/measured classification) and the durable sqlite
journal (:func:`build_scorecard`'s per-section heuristics, including the
Sol correction ffeb367f (reviewed commit b852df1) compute-attribution,
rotation-outcome, and stall-recovery rework).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.baseline_scorecard import (
    Scorecard,
    UsageScan,
    UsageTotals,
    build_scorecard,
    child_transcripts,
    scan_usage,
)
from hermes_orchestrator.db import Database

ISSUE = "INFRA-999"
PROJECT = "demo"


# --------------------------------------------------------------------
# scan_usage / child_transcripts
# --------------------------------------------------------------------


def _assistant_line(
    *,
    request_id: str,
    timestamp: str,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read: int = 0,
    cache_creation: int = 0,
    ephemeral_1h: int = 0,
    ephemeral_5m: int = 0,
    thinking_tokens: int = 0,
) -> str:
    record = {
        "type": "assistant",
        "requestId": request_id,
        "timestamp": timestamp,
        "message": {
            "model": model,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": cache_read,
                "cache_creation_input_tokens": cache_creation,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": ephemeral_1h,
                    "ephemeral_5m_input_tokens": ephemeral_5m,
                },
                "output_tokens_details": {"thinking_tokens": thinking_tokens},
            },
        },
    }
    return json.dumps(record)


def test_scan_usage_dedupes_requestid_and_tolerates_malformed_lines(
    tmp_path: Path,
) -> None:
    # reqA: one complete line.
    # reqB: an early, partial streamed line followed by the final,
    #   complete line for the SAME requestId -- only the last one
    #   (line order, not arrival semantics) should be counted.
    # a malformed (non-JSON) line in between, which must be skipped
    #   silently (counted as malformed, not raised).
    # reqC: one complete line under a different model.
    lines = [
        _assistant_line(
            request_id="reqA",
            timestamp="2026-01-01T00:00:00.000Z",
            model="claude-sonnet-5",
            input_tokens=2,
            output_tokens=3,
            cache_read=10,
            cache_creation=5,
            ephemeral_1h=1,
            ephemeral_5m=4,
            thinking_tokens=2,
        ),
        _assistant_line(
            request_id="reqB",
            timestamp="2026-01-01T00:00:01.000Z",
            model="claude-sonnet-5",
            input_tokens=1,
            output_tokens=1,
        ),
        "{not valid json",
        _assistant_line(
            request_id="reqB",
            timestamp="2026-01-01T00:00:02.000Z",
            model="claude-sonnet-5",
            input_tokens=1,
            output_tokens=50,
            cache_read=20,
            cache_creation=8,
            ephemeral_1h=0,
            ephemeral_5m=8,
            thinking_tokens=30,
        ),
        _assistant_line(
            request_id="reqC",
            timestamp="2026-01-01T00:00:03.000Z",
            model="claude-opus-5",
            input_tokens=4,
            output_tokens=6,
            cache_read=1,
        ),
    ]
    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("\n".join(lines) + "\n")

    scan = scan_usage(transcript)

    assert scan.status == "partial"
    assert scan.malformed_lines == 1
    assert scan.unsupported_records == 0
    assert scan.path == str(transcript)
    assert scan.totals == UsageTotals(
        requests=3,
        input_tokens=7,
        output_tokens=59,
        cache_read_input_tokens=31,
        cache_creation_input_tokens=13,
        cache_creation_1h=1,
        cache_creation_5m=12,
        thinking_tokens=32,
        models=("claude-sonnet-5", "claude-opus-5"),
        first_at="2026-01-01T00:00:00.000Z",
        last_at="2026-01-01T00:00:03.000Z",
    )


def test_scan_usage_missing_file_is_missing_not_an_exception(tmp_path: Path) -> None:
    scan = scan_usage(tmp_path / "missing.jsonl")
    assert scan.status == "missing"
    assert scan.totals == UsageTotals.empty()
    assert scan.malformed_lines == 0
    assert scan.unsupported_records == 0


def test_scan_usage_malformed_record_is_partial(tmp_path: Path) -> None:
    """An assistant-typed record with no usable ``message.usage`` (Sol
    correction ffeb367f, C04) makes the whole scan ``"partial"`` -- it
    is neither silently dropped nor allowed to make the file look fully
    ``"measured"`` -- while still summing what WAS parseable."""

    good = _assistant_line(
        request_id="req-ok",
        timestamp="2026-01-01T00:00:00.000Z",
        model="claude-sonnet-5",
        input_tokens=1,
        output_tokens=1,
    )
    bad = json.dumps(
        {
            "type": "assistant",
            "requestId": "req-bad",
            "timestamp": "2026-01-01T00:00:01.000Z",
            "message": {"model": "claude-sonnet-5"},  # no usage object
        }
    )
    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(good + "\n" + bad + "\n")

    scan = scan_usage(transcript)

    assert scan.status == "partial"
    assert scan.malformed_lines == 0
    assert scan.unsupported_records == 1
    assert scan.totals.requests == 1


def test_scan_usage_readable_zero_usage_is_measured_zero(tmp_path: Path) -> None:
    """A readable transcript with no usage-bearing lines at all is a
    genuine, distinguishable zero -- ``"measured"``, not ``"missing"``
    or ``"partial"`` (Sol correction ffeb367f, C04)."""

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n"
    )

    scan = scan_usage(transcript)

    assert scan.status == "measured"
    assert scan.malformed_lines == 0
    assert scan.unsupported_records == 0
    assert scan.totals == UsageTotals.empty()


def test_scan_usage_codex_style_transcript_is_unsupported_not_measured_zero(
    tmp_path: Path,
) -> None:
    """A transcript written in a foreign, unrecognized format (Codex
    CLI's ``event_msg``/``token_count`` envelope) must never be
    reported as a measured zero -- it is ``"unsupported"`` and its
    records are flagged in ``unsupported_records``, distinguishable
    from the genuinely empty, recognized-format transcript in
    :func:`test_scan_usage_readable_zero_usage_is_measured_zero` above
    (Sol correction e6af3889, packet 3)."""

    transcript = tmp_path / "codex.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "input_tokens": 100,
                            "output_tokens": 50,
                        },
                    }
                ),
                json.dumps(
                    {"type": "event_msg", "payload": {"type": "task_started"}}
                ),
            ]
        )
        + "\n"
    )

    scan = scan_usage(transcript)

    assert scan.status == "unsupported"
    assert scan.unsupported_records == 2
    assert scan.malformed_lines == 0
    assert scan.totals == UsageTotals.empty()


def test_scan_usage_non_string_type_records_are_malformed_not_a_crash(
    tmp_path: Path,
) -> None:
    """Valid JSON with an invalid envelope -- a ``type`` field that is a
    list, mapping, number, or JSON null -- must never raise (Sol
    correction c2d3c500, reviewed commit 689588e: ``record_type in
    FOREIGN_USAGE_EVENT_TYPES`` raised ``TypeError`` for an unhashable
    ``type``). Each such record is a malformed envelope, not an
    ignorable non-assistant record, so it counts as ``malformed_lines``
    -- never ``unsupported_records`` and never silently ignored."""

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"type": []}),
                json.dumps({"type": {}}),
                json.dumps({"type": 5}),
                json.dumps({"type": None}),
            ]
        )
        + "\n"
    )

    scan = scan_usage(transcript)

    assert scan.status == "partial"
    assert scan.malformed_lines == 4
    assert scan.unsupported_records == 0
    assert scan.totals == UsageTotals.empty()


def test_scan_usage_mixed_valid_usage_and_malformed_envelopes_is_partial(
    tmp_path: Path,
) -> None:
    """A transcript mixing genuine usage lines with malformed envelopes
    (list-valued and mapping-valued ``type``) keeps the known totals
    from the valid lines and reports ``"partial"``, counting the
    malformed ones -- it must never crash or discard the valid usage
    (Sol correction c2d3c500, reviewed commit 689588e)."""

    lines = [
        _assistant_line(
            request_id="req-1",
            timestamp="2026-01-01T00:00:00.000Z",
            model="claude-sonnet-5",
            input_tokens=1,
            output_tokens=1,
        ),
        json.dumps({"type": []}),
        _assistant_line(
            request_id="req-2",
            timestamp="2026-01-01T00:00:01.000Z",
            model="claude-sonnet-5",
            input_tokens=2,
            output_tokens=2,
        ),
        json.dumps({"type": {}}),
        _assistant_line(
            request_id="req-3",
            timestamp="2026-01-01T00:00:02.000Z",
            model="claude-opus-5",
            input_tokens=3,
            output_tokens=3,
        ),
    ]
    transcript = tmp_path / "lead.jsonl"
    transcript.write_text("\n".join(lines) + "\n")

    scan = scan_usage(transcript)

    assert scan.status == "partial"
    assert scan.malformed_lines == 2
    assert scan.unsupported_records == 0
    assert scan.totals.requests == 3
    assert scan.totals.input_tokens == 6
    assert scan.totals.output_tokens == 6


def test_scan_usage_windows_to_the_delivery_wall_clock(tmp_path: Path) -> None:
    """INFRA-305: one lead serves many issues; usage outside the issue's
    wall-clock window is not that delivery's cost. Records without a
    parseable timestamp are excluded when a window is requested."""

    def record(request_id: str, timestamp: str | None, output: int) -> str:
        body = {
            "type": "assistant",
            "requestId": request_id,
            "message": {
                "model": "claude-fable-5-1",
                "usage": {
                    "input_tokens": 1,
                    "output_tokens": output,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                },
            },
        }
        if timestamp is not None:
            body["timestamp"] = timestamp
        return json.dumps(body)

    transcript = tmp_path / "lead.jsonl"
    transcript.write_text(
        "\n".join(
            [
                record("req-before", "2026-09-14T00:59:59.000Z", 100),
                record("req-inside-1", "2026-09-14T01:30:00.000Z", 10),
                record("req-inside-2", "2026-09-14T02:30:00.000Z", 20),
                record("req-after", "2026-09-14T03:30:00.000Z", 1000),
                record("req-untimed", None, 5000),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    whole = scan_usage(transcript)
    assert whole.status == "measured"
    assert whole.totals.requests == 5
    assert whole.totals.output_tokens == 6130

    windowed = scan_usage(
        transcript,
        since="2026-09-14T01:00:00+00:00",
        until="2026-09-14T03:00:00+00:00",
    )
    assert windowed.status == "measured"
    assert windowed.totals.requests == 2
    assert windowed.totals.output_tokens == 30
    assert windowed.totals.first_at == "2026-09-14T01:30:00.000Z"
    assert windowed.totals.last_at == "2026-09-14T02:30:00.000Z"

    open_ended = scan_usage(transcript, since="2026-09-14T03:00:00+00:00")
    assert open_ended.totals.requests == 1
    assert open_ended.totals.output_tokens == 1000


def test_child_transcripts_matches_verified_claude_code_layout(
    tmp_path: Path,
) -> None:
    """<config>/projects/<slug>/<session_id>/subagents/agent-*.jsonl --
    verified read-only against a live profile's projects directory (see
    the module docstring)."""

    config_dir = tmp_path / "profile"
    session_id = "9eec08d5-fdb3-449d-ad31-f635d5abfd23"
    project_dir = config_dir / "projects" / "-Users-x-project"
    subagents = project_dir / session_id / "subagents"
    subagents.mkdir(parents=True)
    (project_dir / f"{session_id}.jsonl").write_text("")
    agent_a = subagents / "agent-aaa0000000000000a.jsonl"
    agent_b = subagents / "agent-bbb0000000000000b.jsonl"
    agent_a.write_text("")
    agent_b.write_text("")
    # A sibling meta file must NOT match agent-*.jsonl.
    (subagents / "agent-bbb0000000000000b.meta.json").write_text("{}")
    # A tool-results sibling directory, and a different session's own
    # subagents directory, must not leak into this session's results.
    (project_dir / session_id / "tool-results").mkdir()
    (project_dir / session_id / "tool-results" / "agent-zzz.jsonl").write_text("")
    other_session = project_dir / "other-session" / "subagents"
    other_session.mkdir(parents=True)
    (other_session / "agent-ccc.jsonl").write_text("")

    found = child_transcripts(config_dir, session_id)

    assert found == tuple(sorted([agent_a, agent_b]))


def test_child_transcripts_missing_directory_is_empty(tmp_path: Path) -> None:
    assert child_transcripts(tmp_path / "nope", "some-session") == ()


# --------------------------------------------------------------------
# build_scorecard
# --------------------------------------------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _insert(database: Database, table: str, values: dict[str, object]) -> None:
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    database.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})",
        tuple(values.values()),
    )


T0 = "2026-09-01T00:00:00+00:00"
T1 = "2026-09-01T00:00:05+00:00"
T2 = "2026-09-01T00:00:10+00:00"
T2B = "2026-09-01T00:00:11+00:00"
T3 = "2026-09-01T00:05:10+00:00"


def _issue_events(
    database: Database, issue_id: str, *, admitted_at: str, last_at: str
) -> None:
    _insert(
        database,
        "events",
        {
            "event_id": f"event-{issue_id}-admitted",
            "occurred_at": admitted_at,
            "event_type": "issue.admitted",
            "aggregate_type": "issue",
            "aggregate_id": issue_id,
            "actor": "orchestrator",
            "payload_json": "{}",
        },
    )
    _insert(
        database,
        "events",
        {
            "event_id": f"event-{issue_id}-transitioned",
            "occurred_at": last_at,
            "event_type": "issue.transitioned",
            "aggregate_type": "issue",
            "aggregate_id": issue_id,
            "actor": "orchestrator",
            "payload_json": "{}",
        },
    )


def _seed_scorecard_fixture(database: Database) -> None:
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-1",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": ISSUE,
            "cell_id": "cell-1",
            "session_id": "sess-1",
            "profile_alias": "max-a",
            "instruction_id": "instr-1",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )

    _insert(
        database,
        "reviews",
        {
            "review_id": "review-1",
            "project_key": PROJECT,
            "issue_id": ISSUE,
            "event_id": "event-review-1",
            "repository": "org/repo",
            "branch": "feature/infra-999",
            "pr_number": 1,
            "reviewed_sha": "cand-1",
            "state": "corrections_required",
            "created_at": T0,
            "updated_at": T1,
        },
    )
    _insert(
        database,
        "reviews",
        {
            "review_id": "review-2",
            "project_key": PROJECT,
            "issue_id": ISSUE,
            "event_id": "event-review-2",
            "repository": "org/repo",
            "branch": "feature/infra-999",
            "pr_number": 1,
            "reviewed_sha": "cand-2",
            "state": "merged",
            "merge_sha": "mergesha123",
            "created_at": T1,
            "updated_at": T2,
        },
    )

    _insert(
        database,
        "merge_settlements",
        {
            "settlement_id": "settlement-1",
            "project_key": PROJECT,
            "issue_id": ISSUE,
            "event_id": "event-settlement-1",
            "repository": "org/repo",
            "branch": "feature/infra-999",
            "pr_number": 1,
            "base_sha": "basesha000",
            "candidate_sha": "cand-2",
            "thread_id": "thread-1",
            "thread_generation": 1,
            "manifest_version": 1,
            "path": "guarded",
            "state": "settled",
            "merge_sha": "mergesha123",
            "created_at": T1,
            "updated_at": T2,
        },
    )

    _insert(
        database,
        "runtime_activations",
        {
            "activation_id": "activation-1",
            "schema_version": 1,
            "generation": 7,
            "binary_path": "/bin/hermes",
            "checkout_root": "/checkout",
            "git_sha": "mergesha123",
            "database_schema": 95,
            "state": "active",
            "activated_at": T2,
            "updated_at": T2,
        },
    )

    _insert(
        database,
        "lead_corrections",
        {
            "correction_id": "correction-1",
            "project_key": PROJECT,
            "issue_id": ISSUE,
            "source": "codex_review",
            "repository": "org/repo",
            "branch": "feature/infra-999",
            "pr_number": 1,
            "reviewed_sha": "cand-1",
            "packets_json": json.dumps([{"a": 1}, {"b": 2}]),
            "state": "acknowledged",
            "created_at": T0,
        },
    )

    _insert(
        database,
        "operator_decisions",
        {
            "decision_id": "decision-1",
            "issue_id": ISSUE,
            "project_key": PROJECT,
            "cell_id": "cell-1",
            "session_id": "sess-1",
            "actor": "lead",
            "choice": "proceed",
            "status": "approved",
            "recorded_at": T1,
        },
    )

    # Events tied to the issue directly, and to the correction (one of
    # this issue's other aggregate ids) -- exercises both
    # aggregate_type='issue' wall bounds and the aggregate-id join used
    # for operator-actor attribution/coordination.
    _insert(
        database,
        "events",
        {
            "event_id": "event-1",
            "occurred_at": T0,
            "event_type": "issue.admitted",
            "aggregate_type": "issue",
            "aggregate_id": ISSUE,
            "actor": "orchestrator",
            "payload_json": "{}",
        },
    )
    _insert(
        database,
        "events",
        {
            "event_id": "event-2",
            "occurred_at": T1,
            "event_type": "lead_correction.queued",
            "aggregate_type": "lead_correction",
            "aggregate_id": "correction-1",
            "actor": "lead",
            "payload_json": "{}",
        },
    )
    _insert(
        database,
        "events",
        {
            "event_id": "event-3",
            "occurred_at": T2,
            "event_type": "lead_correction.acknowledged",
            "aggregate_type": "lead_correction",
            "aggregate_id": "correction-1",
            "actor": "operator",
            "payload_json": "{}",
        },
    )
    _insert(
        database,
        "events",
        {
            "event_id": "event-4",
            "occurred_at": T3,
            "event_type": "issue.transitioned",
            "aggregate_type": "issue",
            "aggregate_id": ISSUE,
            "actor": "orchestrator",
            "payload_json": "{}",
        },
    )

    for index in range(2):
        _insert(
            database,
            "managed_launches",
            {
                "launch_id": f"launch-{index}",
                "cell_id": "cell-1",
                "session_id": "sess-1",
                "generation": 1,
                "launched_at": T2,
            },
        )

    _insert(
        database,
        "subagent_packets",
        {
            "packet_id": "packet-1",
            "issue_id": ISSUE,
            "project_key": PROJECT,
            "cell_id": "cell-1",
            "session_id": "sess-1",
            "generation": 1,
            "model_tier": "sonnet",
            "effort": "high",
            "allowed_files_json": "[]",
            "worktree": "/work",
            "depends_on_json": "[]",
            "red_test": "",
            "verification_json": "[]",
            "invariants": "",
            "resource_note": "",
            "state": "failed",
            "created_at": T2,
            "updated_at": T2,
        },
    )

    for index, command in enumerate(
        ["pytest tests/test_x.py -q", "pytest tests/test_x.py -q"]
    ):
        _insert(
            database,
            "verification_receipts",
            {
                "receipt_id": f"receipt-{index}",
                "schema_version": 1,
                "gate_id": "gate-1",
                "command": command,
                "tree_hash": "tree",
                "dirty_patch_hash": "dirty",
                "dependency_hash": "dep",
                "runner_fingerprint": "runner",
                "exit_code": 0,
                "test_counts": "{}",
                "duration_seconds": 12.5 if index == 0 else 7.5,
                "output_hash": "out",
                "signature": "sig",
                "created_at": T2,
            },
        )

    _insert(
        database,
        "control_operations",
        {
            "operation_id": "control-1",
            "schema_version": 1,
            "kind": "review.settled",
            "project_key": PROJECT,
            "cell_id": "cell-1",
            "session_id": "sess-1",
            "dedup_key": "dedup-1",
            "result_json": "{}",
            "state": "acknowledged",
            "created_at": T2,
            "updated_at": T2,
        },
    )
    _insert(
        database,
        "control_operations",
        {
            "operation_id": "control-2",
            "schema_version": 1,
            "kind": "children.refill",
            "project_key": PROJECT,
            "cell_id": "cell-1",
            "session_id": "sess-1",
            "dedup_key": "dedup-2",
            "result_json": "{}",
            "state": "acknowledged",
            "created_at": T2,
            "updated_at": T2,
        },
    )

    _insert(
        database,
        "resource_samples",
        {
            "sample_id": "sample-1",
            "sampled_at": T2,
            "pressure": "yellow",
            "available_memory_bytes": 2000,
            "total_memory_bytes": 8000,
            "swap_used_bytes": 0,
            "load_one": 1.0,
            "logical_cpus": 8,
            "disk_json": "{}",
            "managed_rss_bytes": 500,
        },
    )
    _insert(
        database,
        "resource_samples",
        {
            "sample_id": "sample-2",
            "sampled_at": T2B,
            "pressure": "red",
            "available_memory_bytes": 1000,
            "total_memory_bytes": 8000,
            "swap_used_bytes": 100,
            "load_one": 2.0,
            "logical_cpus": 8,
            "disk_json": "{}",
            "managed_rss_bytes": 800,
        },
    )


def test_build_scorecard_reports_every_section_exactly(database: Database) -> None:
    _seed_scorecard_fixture(database)

    scorecard = build_scorecard(database, project_key=PROJECT, issue_id=ISSUE)

    assert scorecard.delivery.candidates_submitted == 2
    assert scorecard.delivery.reviews_by_state == (
        ("corrections_required", 1),
        ("merged", 1),
    )
    assert scorecard.delivery.correction_rounds == 1
    assert scorecard.delivery.correction_packets == 2
    assert scorecard.delivery.merged_review_id == "review-2"
    assert scorecard.delivery.merge_sha == "mergesha123"
    assert scorecard.delivery.settled_at == T2
    assert scorecard.delivery.activated_generation == 7
    assert scorecard.delivery.admitted is True
    assert scorecard.delivery.completed is True
    assert scorecard.delivery.failed_or_abandoned_reviews == 0
    assert scorecard.delivery.failed_or_abandoned_packets == 1

    assert scorecard.human.operator_decisions == 1
    assert scorecard.human.operator_actor_events == 1
    assert scorecard.human.coordination_seconds == pytest.approx(300.0)
    assert scorecard.human.assignment_replay_holds == 0
    assert scorecard.human.residual_dispositions == 0

    assert scorecard.launches.managed_launches == 2
    assert scorecard.launches.duplicate_launch_indicators == 1
    assert scorecard.launches.failed_launch_reseats == 0
    assert scorecard.launches.rotations_completed == 0
    assert scorecard.launches.rotations_pending == 0

    assert scorecard.recovery.control_operations_actionable == 1
    assert scorecard.recovery.control_operations_non_actionable == 1
    assert scorecard.recovery.control_operations_by_kind == (
        ("children.refill", 1),
        ("review.settled", 1),
    )
    assert scorecard.recovery.stall_consultations == 0
    assert scorecard.recovery.recovery_intervals == ()

    assert scorecard.verification.unattributed_receipts == 2
    assert scorecard.verification.unattributed_duration_seconds == pytest.approx(20.0)
    assert scorecard.verification.repeated_verification == 1
    assert scorecard.verification.packets_by_tier_effort_state == (
        ("sonnet", "high", "failed", 1),
    )

    assert scorecard.wall.first_at == T0
    assert scorecard.wall.last_at == T3
    assert scorecard.wall.elapsed_seconds == pytest.approx(310.0)

    assert scorecard.host.samples == 2
    assert scorecard.host.max_pressure == "red"
    assert scorecard.host.min_available_memory_bytes == 1000
    assert scorecard.host.max_managed_rss_bytes == 800

    # No transcript was supplied for this issue's one root (sess-1):
    # coverage must say so explicitly rather than reporting a quiet
    # measured zero (Sol correction ffeb367f, C04).
    assert scorecard.compute.coverage.expected_roots == 1
    assert scorecard.compute.coverage.supplied_roots == 0
    assert scorecard.compute.coverage.measured_roots == 0
    assert scorecard.compute.coverage.complete is False
    assert scorecard.compute.attributed == UsageTotals.empty()
    assert any(
        "compute coverage is incomplete" in note for note in scorecard.notes
    )
    assert any(
        "verification_receipts carries no issue/candidate join" in note
        for note in scorecard.notes
    )


def test_build_scorecard_no_evidence_is_zeros_and_notes(database: Database) -> None:
    scorecard = build_scorecard(
        database, project_key=PROJECT, issue_id="INFRA-000-NOTHING"
    )

    assert scorecard.delivery.candidates_submitted == 0
    assert scorecard.delivery.reviews_by_state == ()
    assert scorecard.delivery.merged_review_id is None
    assert scorecard.delivery.admitted is False
    assert scorecard.delivery.completed is False

    assert scorecard.human.operator_decisions == 0
    assert scorecard.human.coordination_seconds == 0.0

    assert scorecard.launches.managed_launches == 0
    assert scorecard.launches.duplicate_launch_indicators == 0
    assert scorecard.launches.rotations_completed == 0
    assert scorecard.launches.rotations_pending == 0

    assert scorecard.recovery.terminal_wakes == 0
    assert scorecard.recovery.control_operations_by_kind == ()
    assert scorecard.recovery.stall_consultations == 0

    assert scorecard.verification.unattributed_receipts == 0

    assert scorecard.compute.coverage.expected_roots == 0
    assert scorecard.compute.attributed == UsageTotals.empty()
    assert scorecard.compute.coverage.complete is False

    assert scorecard.wall.first_at is None
    assert scorecard.wall.last_at is None
    assert scorecard.wall.elapsed_seconds is None

    assert scorecard.host.samples == 0
    assert scorecard.host.max_pressure is None

    assert len(scorecard.notes) >= 1


def test_build_scorecard_with_transcripts_populates_compute(
    database: Database, tmp_path: Path
) -> None:
    _seed_scorecard_fixture(database)
    lead = tmp_path / "lead.jsonl"
    lead.write_text(
        _assistant_line(
            request_id="lead-1",
            timestamp=T0,
            model="claude-sonnet-5",
            input_tokens=10,
            output_tokens=20,
        )
        + "\n"
    )

    scorecard = build_scorecard(
        database,
        project_key=PROJECT,
        issue_id=ISSUE,
        transcripts={"sess-1": lead},
        now=None,
    )

    assert scorecard.compute.attributed.requests == 1
    assert scorecard.compute.coverage.supplied_roots == 1
    assert scorecard.compute.coverage.measured_roots == 1
    assert scorecard.compute.coverage.partial_roots == 0
    # The IMPLEMENTATION transcripts are fully and cleanly measured
    # (there are no descendants, so descendants_complete is vacuously
    # True), but aggregate completeness additionally requires
    # reviewer/control-root coverage, which these transcripts never
    # supply (Sol correction e6af3889) -- complete is False even
    # though both narrower flags are True.
    assert scorecard.compute.coverage.implementation_roots_complete is True
    assert scorecard.compute.coverage.descendants_complete is True
    assert scorecard.compute.coverage.complete is False
    assert scorecard.compute.coverage.reviewer_control_roots == "not_covered"
    assert any(
        "reviewer/control-root usage" in gap
        for gap in scorecard.compute.coverage.gaps
    )
    assert any(
        "implementation_roots_complete" in note for note in scorecard.notes
    )
    assert not any(
        note == "compute coverage is incomplete -- see compute.coverage.gaps"
        for note in scorecard.notes
    )
    root = scorecard.compute.roots[0]
    assert root.session_id == "sess-1"
    assert root.role == "assignment"
    assert root.attribution == "attributed"
    assert isinstance(root.scan, UsageScan)


def test_scorecard_as_dict_round_trips_through_json(database: Database) -> None:
    _seed_scorecard_fixture(database)
    scorecard = build_scorecard(database, project_key=PROJECT, issue_id=ISSUE)

    encoded = json.dumps(scorecard.as_dict())
    decoded = json.loads(encoded)

    assert decoded["issue_id"] == ISSUE
    assert decoded["delivery"]["candidates_submitted"] == 2
    assert decoded["verification"]["unattributed_receipts"] == 2
    assert decoded["verification"]["packets_by_tier_effort_state"] == [
        {"model_tier": "sonnet", "effort": "high", "state": "failed", "count": 1}
    ]
    assert decoded["compute"]["coverage"]["complete"] is False
    assert isinstance(scorecard, Scorecard)


# --------------------------------------------------------------------
# Compute attribution (Sol correction ffeb367f, C04)
# --------------------------------------------------------------------


def test_compute_overlapping_issues_do_not_absorb_unrelated_evidence(
    database: Database, tmp_path: Path
) -> None:
    """Two issues share one session. An independent probe's
    verification receipt is reported as unattributed evidence for
    BOTH, never charged as either issue's cost. A child positively
    bound to issue B's packet is excluded from issue A's totals as
    ``"foreign"`` and correctly attributed to B. The shared root
    session's own usage is reported as ``"shared"``, never silently
    split or double-counted as ``"attributed"`` for both."""

    issue_a = "INFRA-401"
    issue_b = "INFRA-402"
    session_id = "sess-shared"
    cell_id = "cell-shared"

    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-a",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_a,
            "cell_id": cell_id,
            "session_id": session_id,
            "profile_alias": "max-a",
            "instruction_id": "instr-a",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-b",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_b,
            "cell_id": cell_id,
            "session_id": session_id,
            "profile_alias": "max-a",
            "instruction_id": "instr-b",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T1,
            "updated_at": T1,
        },
    )
    _issue_events(database, issue_a, admitted_at=T0, last_at=T3)
    _issue_events(database, issue_b, admitted_at=T1, last_at=T3)

    # The independent probe: a verification receipt inside both issues'
    # windows, tied to neither.
    _insert(
        database,
        "verification_receipts",
        {
            "receipt_id": "receipt-probe",
            "schema_version": 1,
            "gate_id": "gate-1",
            "command": "pytest -q",
            "tree_hash": "tree",
            "dirty_patch_hash": "dirty",
            "dependency_hash": "dep",
            "runner_fingerprint": "runner",
            "exit_code": 0,
            "test_counts": "{}",
            "duration_seconds": 99.0,
            "output_hash": "out",
            "signature": "sig",
            "created_at": T2,
        },
    )

    # Issue B's own packet, reserving tool-use id "tool-b".
    _insert(
        database,
        "subagent_packets",
        {
            "packet_id": "packet-b",
            "issue_id": issue_b,
            "project_key": PROJECT,
            "cell_id": cell_id,
            "session_id": session_id,
            "generation": 1,
            "model_tier": "sonnet",
            "effort": "high",
            "allowed_files_json": "[]",
            "worktree": "/work",
            "depends_on_json": "[]",
            "red_test": "",
            "verification_json": "[]",
            "invariants": "",
            "resource_note": "",
            "state": "accepted",
            "tool_use_id": "tool-b",
            "created_at": T1,
            "updated_at": T2,
        },
    )
    # A child spawned in the shared session, bound to issue B's packet.
    _insert(
        database,
        "lead_children",
        {
            "session_id": session_id,
            "child_id": "child-a",
            "state": "completed",
            "started_at": T1,
            "completed_at": T2,
        },
    )
    _insert(
        database,
        "lead_child_invocations",
        {
            "session_id": session_id,
            "child_id": "child-a",
            "tool_use_id": "tool-b",
            "source": "launch_result",
            "bound_at": T1,
        },
    )

    child_transcript = tmp_path / "child-a.jsonl"
    child_transcript.write_text(
        _assistant_line(
            request_id="child-a-1",
            timestamp=T1,
            model="claude-sonnet-5",
            input_tokens=5,
            output_tokens=5,
        )
        + "\n"
    )
    root_transcript = tmp_path / "root.jsonl"
    root_transcript.write_text(
        _assistant_line(
            request_id="root-1",
            timestamp=T0,
            model="claude-sonnet-5",
            input_tokens=7,
            output_tokens=7,
        )
        + "\n"
    )

    scorecard_a = build_scorecard(
        database,
        project_key=PROJECT,
        issue_id=issue_a,
        transcripts={session_id: root_transcript},
        child_transcripts={"child-a": child_transcript},
    )
    scorecard_b = build_scorecard(
        database,
        project_key=PROJECT,
        issue_id=issue_b,
        transcripts={session_id: root_transcript},
        child_transcripts={"child-a": child_transcript},
    )

    # Neither issue absorbs the unrelated receipt as its own cost --
    # both report it as unattributed evidence.
    assert scorecard_a.verification.unattributed_receipts == 1
    assert scorecard_a.verification.unattributed_duration_seconds == pytest.approx(
        99.0
    )
    assert scorecard_b.verification.unattributed_receipts == 1

    # child-a is issue B's, positively identified: excluded from A.
    child_in_a = next(
        d for d in scorecard_a.compute.descendants if d.child_id == "child-a"
    )
    assert child_in_a.attribution == "foreign"
    assert scorecard_a.compute.coverage.foreign_descendants_excluded == 1

    child_in_b = next(
        d for d in scorecard_b.compute.descendants if d.child_id == "child-a"
    )
    assert child_in_b.attribution == "attributed"

    # The shared root session's usage is explicit "shared" cost for
    # both, never each issue's own "attributed" total.
    root_in_a = next(
        r for r in scorecard_a.compute.roots if r.session_id == session_id
    )
    root_in_b = next(
        r for r in scorecard_b.compute.roots if r.session_id == session_id
    )
    assert root_in_a.attribution == "shared"
    assert root_in_b.attribution == "shared"
    assert scorecard_a.compute.shared.requests == 1
    assert scorecard_a.compute.attributed == UsageTotals.empty()
    # B's attributed total is child-a's usage only (its own root is
    # shared, not attributed).
    assert scorecard_b.compute.attributed.requests == 1
    assert scorecard_b.compute.attributed.input_tokens == 5


def test_compute_reseat_includes_incumbent_and_replacement_roots(
    database: Database, tmp_path: Path
) -> None:
    """A reseat's incumbent AND replacement sessions both spent tokens;
    both must be reconciled into the account (Sol correction ffeb367f,
    C04) -- neither is silently dropped in favor of the other."""

    issue_id = "INFRA-410"
    _insert(
        database,
        "failed_launch_reseats",
        {
            "reseat_id": "reseat-1",
            "project_key": PROJECT,
            "cell_id": "cell-r",
            "issue_id": issue_id,
            "lane_role": "development",
            "incumbent_session_id": "sess-inc",
            "incumbent_profile_alias": "max-a",
            "incumbent_generation": 1,
            "replacement_session_id": "sess-repl",
            "replacement_profile_alias": "max-b",
            "assignment_id": "assign-orig",
            "state": "completed",
            "created_at": T0,
            "updated_at": T1,
            "transferred_at": T1,
            "completed_at": T2,
        },
    )

    incumbent = tmp_path / "incumbent.jsonl"
    incumbent.write_text(
        _assistant_line(
            request_id="inc-1",
            timestamp=T0,
            model="claude-sonnet-5",
            input_tokens=3,
            output_tokens=4,
        )
        + "\n"
    )
    replacement = tmp_path / "replacement.jsonl"
    replacement.write_text(
        _assistant_line(
            request_id="repl-1",
            timestamp=T1,
            model="claude-sonnet-5",
            input_tokens=5,
            output_tokens=6,
        )
        + "\n"
    )

    scorecard = build_scorecard(
        database,
        project_key=PROJECT,
        issue_id=issue_id,
        transcripts={"sess-inc": incumbent, "sess-repl": replacement},
    )

    roles = {root.session_id: root.role for root in scorecard.compute.roots}
    assert roles == {"sess-inc": "incumbent", "sess-repl": "replacement"}
    assert all(
        root.attribution == "attributed" for root in scorecard.compute.roots
    )
    assert scorecard.compute.attributed.requests == 2
    assert scorecard.compute.attributed.input_tokens == 8
    assert scorecard.compute.attributed.output_tokens == 10
    assert scorecard.compute.coverage.expected_roots == 2
    assert scorecard.compute.coverage.supplied_roots == 2
    assert scorecard.compute.coverage.measured_roots == 2
    assert scorecard.compute.coverage.partial_roots == 0
    assert scorecard.compute.coverage.implementation_roots_complete is True
    assert scorecard.compute.coverage.descendants_complete is True
    # reviewer/control-root usage is never covered by these transcripts
    # (Sol correction e6af3889): aggregate complete is False even
    # though both roots are fully measured.
    assert scorecard.compute.coverage.complete is False


def test_compute_missing_root_flags_incomplete_coverage(database: Database) -> None:
    """A root with no supplied transcript is ``"missing"``, and
    coverage explicitly names the gap rather than reporting a quiet
    measured zero (Sol correction ffeb367f, C04)."""

    issue_id = "INFRA-411"
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-411",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_id,
            "cell_id": "cell-411",
            "session_id": "sess-411",
            "profile_alias": "max-a",
            "instruction_id": "instr-411",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )

    scorecard = build_scorecard(database, project_key=PROJECT, issue_id=issue_id)

    root = scorecard.compute.roots[0]
    assert root.scan.status == "missing"
    assert root.attribution == "missing"
    assert scorecard.compute.coverage.complete is False
    assert any("sess-411" in gap for gap in scorecard.compute.coverage.gaps)


def test_compute_root_transcript_partial_scan_blocks_implementation_complete(
    database: Database, tmp_path: Path
) -> None:
    """A root transcript with one genuinely measured usage line plus
    one malformed line is ``"partial"`` (Sol correction e6af3889,
    packet 3): a partial scan must never count as fully "measured"
    coverage. The root is counted in ``partial_roots``, not
    ``measured_roots``; ``implementation_roots_complete`` is False, and
    so is the aggregate ``complete``."""

    issue_id = "INFRA-430"
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-430",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_id,
            "cell_id": "cell-430",
            "session_id": "sess-430",
            "profile_alias": "max-a",
            "instruction_id": "instr-430",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )

    transcript = tmp_path / "root.jsonl"
    transcript.write_text(
        _assistant_line(
            request_id="req-1",
            timestamp=T0,
            model="claude-sonnet-5",
            input_tokens=1,
            output_tokens=1,
        )
        + "\n"
        + "{not valid json\n"
    )

    scorecard = build_scorecard(
        database,
        project_key=PROJECT,
        issue_id=issue_id,
        transcripts={"sess-430": transcript},
    )

    root = scorecard.compute.roots[0]
    assert root.scan.status == "partial"
    assert scorecard.compute.coverage.partial_roots == 1
    assert scorecard.compute.coverage.measured_roots == 0
    assert scorecard.compute.coverage.implementation_roots_complete is False
    assert scorecard.compute.coverage.complete is False


def test_compute_root_transcript_unsupported_format_flagged_not_measured(
    database: Database, tmp_path: Path
) -> None:
    """A root transcript written entirely in an unrecognized format
    (Codex's ``event_msg``/``token_count`` envelope) is ``"unsupported"``
    -- never a measured zero (Sol correction e6af3889, packets 3-4).
    It is excluded from ``measured_roots``, its attribution is
    ``"missing"`` (cost cannot be known from an unreadable format), and
    the gap is carried through to ``Scorecard.notes``."""

    issue_id = "INFRA-431"
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-431",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_id,
            "cell_id": "cell-431",
            "session_id": "sess-431",
            "profile_alias": "max-a",
            "instruction_id": "instr-431",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )

    transcript = tmp_path / "codex-root.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "input_tokens": 10,
                    "output_tokens": 5,
                },
            }
        )
        + "\n"
    )

    scorecard = build_scorecard(
        database,
        project_key=PROJECT,
        issue_id=issue_id,
        transcripts={"sess-431": transcript},
    )

    root = scorecard.compute.roots[0]
    assert root.scan.status == "unsupported"
    assert root.attribution == "missing"
    assert scorecard.compute.coverage.measured_roots == 0
    assert scorecard.compute.coverage.partial_roots == 0
    assert scorecard.compute.coverage.implementation_roots_complete is False
    assert any("unsupported" in gap for gap in scorecard.compute.coverage.gaps)
    assert any(
        "compute coverage is incomplete" in note for note in scorecard.notes
    )


def test_compute_root_transcript_non_string_type_records_does_not_raise(
    database: Database, tmp_path: Path
) -> None:
    """A root transcript made entirely of valid-JSON, invalid-envelope
    records (list-valued and mapping-valued ``type``) must not raise
    while building the scorecard (Sol correction c2d3c500, reviewed
    commit 689588e). With no genuine usage measured, the malformed
    lines make the scan ``"partial"`` -- counted in ``partial_roots``,
    never ``measured_roots``."""

    issue_id = "INFRA-432"
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-432",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_id,
            "cell_id": "cell-432",
            "session_id": "sess-432",
            "profile_alias": "max-a",
            "instruction_id": "instr-432",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )

    transcript = tmp_path / "root.jsonl"
    transcript.write_text(
        json.dumps({"type": []}) + "\n" + json.dumps({"type": {}}) + "\n"
    )

    scorecard = build_scorecard(
        database,
        project_key=PROJECT,
        issue_id=issue_id,
        transcripts={"sess-432": transcript},
    )

    root = scorecard.compute.roots[0]
    assert root.scan.status == "partial"
    assert root.scan.malformed_lines == 2
    assert root.scan.unsupported_records == 0
    assert scorecard.compute.coverage.measured_roots == 0
    assert scorecard.compute.coverage.partial_roots == 1


# --------------------------------------------------------------------
# Rotations / stalls (Sol correction ffeb367f, C05)
# --------------------------------------------------------------------


def test_launches_rotation_completed_counted_with_empty_queue(
    database: Database,
) -> None:
    """A durably completed rotation is counted from its own event
    outcome even when ``rotation_queue`` is (correctly) already empty
    for it; an unrelated cell's pending queue row is never counted as
    this issue's rotation (Sol correction ffeb367f, C05)."""

    issue_id = "INFRA-413"
    cell_id = "cell-r"
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-413",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_id,
            "cell_id": cell_id,
            "session_id": "sess-r",
            "profile_alias": "max-a",
            "instruction_id": "instr-413",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )
    _issue_events(database, issue_id, admitted_at=T0, last_at=T2)

    _insert(
        database,
        "handoffs",
        {
            "handoff_id": "handoff-1",
            "cell_id": cell_id,
            "state": "completed",
            "document_json": "{}",
            "markdown": "",
            "created_at": T0,
            "updated_at": T1,
        },
    )
    _insert(
        database,
        "events",
        {
            "event_id": "event-rot-attempt",
            "occurred_at": T0,
            "event_type": "lead_rotation.attempt",
            "aggregate_type": "handoff",
            "aggregate_id": "handoff-1",
            "actor": "lead",
            "payload_json": json.dumps({"cell_id": cell_id, "claim_token": "tok"}),
        },
    )
    _insert(
        database,
        "events",
        {
            "event_id": "event-rot-completed",
            "occurred_at": T1,
            "event_type": "lead_rotation.completed",
            "aggregate_type": "handoff",
            "aggregate_id": "handoff-1",
            "actor": "lead",
            "payload_json": json.dumps(
                {
                    "cell_id": cell_id,
                    "replacement_session": "sess-r2",
                    "outcome": "complete",
                }
            ),
        },
    )
    # rotation_queue for this cell is empty -- the completion above
    # already deleted it (production shape).

    # An unrelated cell's PENDING rotation must never be counted here.
    _insert(
        database,
        "rotation_queue",
        {"cell_id": "cell-other", "handoff_id": None, "waiting_since": T0},
    )

    scorecard = build_scorecard(database, project_key=PROJECT, issue_id=issue_id)

    assert scorecard.launches.rotations_completed == 1
    assert scorecard.launches.rotations_pending == 0
    assert scorecard.launches.rotation_seconds == pytest.approx(5.0)
    assert scorecard.launches.rotation_pairs_incomplete == 0


def test_recovery_stall_consultation_resolved_vs_unresolved(
    database: Database,
) -> None:
    """A resolved stall consultation pairs into a complete recovery
    interval through its own ``asked_at``/``resolved_at``; one still
    ``"asked"`` is incomplete with ``seconds=None`` -- never zero or an
    invented duration from "the next tied event" (Sol correction
    ffeb367f, C05). A remedy execution's ledger records only its single
    ``executed_at`` instant: it is counted as an outcome (``
    stall_remedies``), but reports ``seconds=None, complete=False``
    rather than the invented ``seconds=0.0, complete=True`` the
    previous fix still produced (Sol correction e6af3889, packet 4).
    Both rows positively name this issue's own ``issue_id`` in their
    JSON payload, so they attribute as this issue's own -- never
    ``unattributed_recovery``."""

    issue_id = "INFRA-414"
    _issue_events(database, issue_id, admitted_at=T0, last_at=T3)

    _insert(
        database,
        "stall_consultations",
        {
            "consultation_id": "cons-resolved",
            "project_key": PROJECT,
            "reason": "budget",
            "predicate_key": "pred-1",
            "predicate_json": json.dumps({"issue_id": issue_id}),
            "state": "approved",
            "proposed_json": None,
            "remedy_json": None,
            "playbook_hash": None,
            "asked_at": T0,
            "resolved_at": T1,
        },
    )
    _insert(
        database,
        "stall_consultations",
        {
            "consultation_id": "cons-open",
            "project_key": PROJECT,
            "reason": "budget",
            "predicate_key": "pred-2",
            "predicate_json": json.dumps({"issue_id": issue_id}),
            "state": "asked",
            "proposed_json": None,
            "remedy_json": None,
            "playbook_hash": None,
            "asked_at": T2,
            "resolved_at": None,
        },
    )
    _insert(
        database,
        "stall_executions",
        {
            "execution_id": "exec-1",
            "project_key": PROJECT,
            "predicate_key": "pred-1",
            "playbook_hash": None,
            "mode": "automatic",
            "success": 1,
            "detail": json.dumps({"issue_id": issue_id}),
            "executed_at": T1,
        },
    )

    scorecard = build_scorecard(database, project_key=PROJECT, issue_id=issue_id)

    assert scorecard.recovery.stall_consultations == 2
    assert scorecard.recovery.stall_remedies == 1
    assert scorecard.recovery.unattributed_recovery.count == 0

    by_owner = {
        interval.owner_id: interval
        for interval in scorecard.recovery.recovery_intervals
    }
    resolved = by_owner["cons-resolved"]
    assert resolved.complete is True
    assert resolved.seconds == pytest.approx(5.0)
    assert resolved.kind == "stall_consultation"

    unresolved = by_owner["cons-open"]
    assert unresolved.complete is False
    assert unresolved.seconds is None
    assert unresolved.ended_at is None

    remedy = by_owner["exec-1"]
    assert remedy.kind == "stall_remedy"
    assert remedy.complete is False
    assert remedy.seconds is None
    assert remedy.started_at == T1

    assert scorecard.recovery.recovery_seconds_known == pytest.approx(5.0)
    assert scorecard.recovery.recovery_intervals_incomplete == 2


def test_recovery_stall_consultation_without_identity_is_unattributed_for_both_issues(
    database: Database,
) -> None:
    """Two same-project issues have overlapping wall-clock windows. A
    stall consultation asked during the overlap names no issue/cell/
    session identity at all (as every real ``stalls.py`` row does
    today): neither issue may claim its duration as its own recovery
    cost. Both report it, once, under ``unattributed_recovery`` rather
    than each absorbing an unrelated consultation's full duration (Sol
    correction e6af3889, packet 4)."""

    issue_a = "INFRA-420"
    issue_b = "INFRA-421"
    _issue_events(database, issue_a, admitted_at=T0, last_at=T3)
    _issue_events(database, issue_b, admitted_at=T0, last_at=T3)

    _insert(
        database,
        "stall_consultations",
        {
            "consultation_id": "cons-shared",
            "project_key": PROJECT,
            "reason": "budget",
            "predicate_key": "pred-shared",
            "predicate_json": "{}",
            "state": "approved",
            "proposed_json": None,
            "remedy_json": None,
            "playbook_hash": None,
            "asked_at": T1,
            "resolved_at": T2,
        },
    )

    scorecard_a = build_scorecard(database, project_key=PROJECT, issue_id=issue_a)
    scorecard_b = build_scorecard(database, project_key=PROJECT, issue_id=issue_b)

    assert scorecard_a.recovery.recovery_intervals == ()
    assert scorecard_b.recovery.recovery_intervals == ()
    assert scorecard_a.recovery.stall_consultations == 0
    assert scorecard_b.recovery.stall_consultations == 0

    assert scorecard_a.recovery.unattributed_recovery.count == 1
    assert scorecard_b.recovery.unattributed_recovery.count == 1
    assert (
        scorecard_a.recovery.unattributed_recovery.intervals[0].owner_id
        == "cons-shared"
    )
    assert (
        scorecard_b.recovery.unattributed_recovery.intervals[0].owner_id
        == "cons-shared"
    )


def test_recovery_stall_consultation_naming_issue_a_excludes_issue_b(
    database: Database,
) -> None:
    """A stall consultation's ``predicate_json`` names issue A
    explicitly: it attributes to A's own recovery interval with its
    measured seconds, and is excluded entirely from issue B's view --
    never duplicated as B's cost, and never reported as B's
    ``unattributed_recovery`` either, since it IS positively identified
    as belonging to someone else (Sol correction e6af3889, packet 4)."""

    issue_a = "INFRA-422"
    issue_b = "INFRA-423"
    _issue_events(database, issue_a, admitted_at=T0, last_at=T3)
    _issue_events(database, issue_b, admitted_at=T0, last_at=T3)

    _insert(
        database,
        "stall_consultations",
        {
            "consultation_id": "cons-a",
            "project_key": PROJECT,
            "reason": "budget",
            "predicate_key": "pred-a",
            "predicate_json": json.dumps({"issue_id": issue_a}),
            "state": "approved",
            "proposed_json": None,
            "remedy_json": None,
            "playbook_hash": None,
            "asked_at": T1,
            "resolved_at": T2,
        },
    )

    scorecard_a = build_scorecard(database, project_key=PROJECT, issue_id=issue_a)
    scorecard_b = build_scorecard(database, project_key=PROJECT, issue_id=issue_b)

    assert scorecard_a.recovery.stall_consultations == 1
    a_interval = scorecard_a.recovery.recovery_intervals[0]
    assert a_interval.owner_id == "cons-a"
    assert a_interval.seconds == pytest.approx(5.0)
    assert a_interval.complete is True

    assert scorecard_b.recovery.recovery_intervals == ()
    assert scorecard_b.recovery.stall_consultations == 0
    assert scorecard_b.recovery.unattributed_recovery.count == 0


def test_recovery_stall_remedy_executed_at_only_is_incomplete_not_zero(
    database: Database,
) -> None:
    """A remedy execution's ledger records only its single
    ``executed_at`` instant -- that is a real, countable outcome, but
    never proof the remedy took zero time. It counts in
    ``stall_remedies`` with ``seconds=None, complete=False`` (Sol
    correction e6af3889, packet 4, correcting the previous fix's
    invented ``seconds=0.0, complete=True``). Positive identity here
    comes from a ``session_id`` named in ``detail`` that is this
    issue's own session, exercising the session-identity branch of
    :func:`_classify_stall_owner` rather than ``issue_id``."""

    issue_id = "INFRA-424"
    _insert(
        database,
        "lead_assignments",
        {
            "assignment_id": "assign-424",
            "schema_version": 1,
            "project_key": PROJECT,
            "issue_id": issue_id,
            "cell_id": "cell-424",
            "session_id": "sess-424",
            "profile_alias": "max-a",
            "instruction_id": "instr-424",
            "queue_transition": "admit",
            "state": "acknowledged",
            "created_at": T0,
            "updated_at": T0,
        },
    )
    _issue_events(database, issue_id, admitted_at=T0, last_at=T3)

    _insert(
        database,
        "stall_consultations",
        {
            "consultation_id": "cons-424",
            "project_key": PROJECT,
            "reason": "budget",
            "predicate_key": "pred-424",
            "predicate_json": "{}",
            "state": "approved",
            "proposed_json": None,
            "remedy_json": None,
            "playbook_hash": None,
            "asked_at": T0,
            "resolved_at": T1,
        },
    )
    _insert(
        database,
        "stall_executions",
        {
            "execution_id": "exec-424",
            "project_key": PROJECT,
            "predicate_key": "pred-424",
            "playbook_hash": None,
            "mode": "automatic",
            "success": 1,
            "detail": json.dumps({"session_id": "sess-424"}),
            "executed_at": T2,
        },
    )

    scorecard = build_scorecard(database, project_key=PROJECT, issue_id=issue_id)

    assert scorecard.recovery.stall_remedies == 1
    remedy = next(
        interval
        for interval in scorecard.recovery.recovery_intervals
        if interval.kind == "stall_remedy"
    )
    assert remedy.owner_id == "exec-424"
    assert remedy.seconds is None
    assert remedy.complete is False
    assert remedy.started_at == T2
    assert remedy.ended_at is None
    # The consultation itself names no identity, so it lands under
    # unattributed_recovery, never this issue's own recovery_intervals.
    assert scorecard.recovery.unattributed_recovery.count == 1
    assert scorecard.recovery.unattributed_recovery.intervals[0].owner_id == (
        "cons-424"
    )


def test_a_refill_carrying_a_selection_is_actionable(database: Database) -> None:
    """INFRA-313: the ``children.refill`` receipt is housekeeping noise
    EXCEPT when it carries the graph's selection for the slot the
    settled execution freed -- then it is a directive the Builder acts
    on. Same fixture as the exhaustive scorecard test, with the refill
    row's ``result_json`` upgraded to the 313 shape: it moves from the
    non-actionable to the actionable count, ``by_kind`` is unchanged."""

    _seed_scorecard_fixture(database)
    database.execute(
        "UPDATE control_operations SET result_json = ? "
        "WHERE operation_id = 'control-2'",
        (
            json.dumps(
                {
                    "child_id": "child-a",
                    "outstanding": 1,
                    "completed": 1,
                    "selected": [
                        {"node_id": "packet:" + "a" * 32, "packet_id": "a" * 32,
                         "issue_id": ISSUE}
                    ],
                }
            ),
        ),
    )

    scorecard = build_scorecard(database, project_key=PROJECT, issue_id=ISSUE)

    assert scorecard.recovery.control_operations_actionable == 2
    assert scorecard.recovery.control_operations_non_actionable == 0
    assert scorecard.recovery.control_operations_by_kind == (
        ("children.refill", 1),
        ("review.settled", 1),
    )

    # An empty list and malformed JSON both stay non-actionable.
    for raw in ('{"selected": []}', "not json"):
        database.execute(
            "UPDATE control_operations SET result_json = ? "
            "WHERE operation_id = 'control-2'",
            (raw,),
        )
        again = build_scorecard(database, project_key=PROJECT, issue_id=ISSUE)
        assert again.recovery.control_operations_actionable == 1
        assert again.recovery.control_operations_non_actionable == 1
