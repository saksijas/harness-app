"""Codex seats slice 5: a Codex seat's hooks key on the harness seat
session, so its children are tracked like a Claude lead's."""

from __future__ import annotations

import io
import json
import tomllib
from pathlib import Path

import pytest

from hermes_orchestrator.codex_seat import (
    SEAT_SESSION_ENV,
    CodexSeatHooks,
    CodexSeatSpec,
    render_profile,
    seat_hook_payload,
)
from hermes_orchestrator.db import Database
from tests.test_cli import invoke
from tests.test_cli_child_start_gate import (
    SESSION,
    lead_children_row,
    seed_active_cell,
    seed_admitted_issue,
    seed_one_live_assignment,
)

#: Codex's own session id for this seat (never the harness one).
NATIVE = "01a0eeaf-a80c-7051-a886-b31c34a59329"
AGENT = "01a0eeaf-ee4b-7603-85ca-fe94e6932112"


def test_payload_rewrite_only_inside_a_codex_seat() -> None:
    raw = json.dumps({"session_id": NATIVE, "agent_id": AGENT}).encode()

    rewritten = json.loads(seat_hook_payload(raw, {SEAT_SESSION_ENV: SESSION}))

    assert rewritten == {
        "session_id": SESSION,
        "native_session_id": NATIVE,
        "agent_id": AGENT,
    }
    # A Claude seat (no seat variable), a non-object, or no session id:
    # byte-identical.
    assert seat_hook_payload(raw, {}) == raw
    assert seat_hook_payload(b"not json", {SEAT_SESSION_ENV: SESSION}) == b"not json"
    assert seat_hook_payload(b"[1]", {SEAT_SESSION_ENV: SESSION}) == b"[1]"
    same = json.dumps({"session_id": SESSION}).encode()
    assert json.loads(seat_hook_payload(same, {SEAT_SESSION_ENV: SESSION})) == {
        "session_id": SESSION
    }


def test_profile_wires_child_hooks(tmp_path: Path) -> None:
    hooks = CodexSeatHooks(
        stop="s", session_start="t", subagent_start="cs", subagent_stop="cx"
    )
    parsed = tomllib.loads(
        render_profile(
            CodexSeatSpec(seat_session=SESSION, codex_home=tmp_path, hooks=hooks)
        )
    )

    assert parsed["hooks"]["SubagentStart"][0]["hooks"][0]["command"] == "cs"
    assert parsed["hooks"]["SubagentStop"][0]["hooks"][0]["command"] == "cx"


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir()
    return directory


def _hook(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch, verb: str, payload: dict
) -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    return invoke(["--state-dir", str(state_dir), "hook", verb]).exit_code


def test_codex_children_are_tracked_on_the_seat_session(
    state_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The payload shapes recorded live from codex-cli 0.151.0: Codex's
    SubagentStart/SubagentStop name ITS session, never the harness seat's."""

    seed_active_cell(state_dir)
    seed_admitted_issue(state_dir, issue_id="INFRA-codex-child", state="in_development")
    seed_one_live_assignment(
        state_dir, assignment_id="assign-codex", issue_id="INFRA-codex-child"
    )
    monkeypatch.setenv(SEAT_SESSION_ENV, SESSION)
    rollout = tmp_path / "sessions" / f"rollout-{NATIVE}.jsonl"
    common = {
        "session_id": NATIVE,
        "turn_id": "01a0eeaf-ee8b-7c02-afc3-d9fa31a79203",
        "transcript_path": str(rollout),
        "cwd": str(tmp_path),
        "model": "gpt-5.6-sol",
        "permission_mode": "bypassPermissions",
        "agent_id": AGENT,
        "agent_type": "default",
    }

    assert (
        _hook(
            state_dir,
            monkeypatch,
            "child-start",
            {**common, "hook_event_name": "SubagentStart"},
        )
        == 0
    )
    assert lead_children_row(state_dir, child_id=AGENT) == ("started",)
    assert lead_children_row(state_dir, session_id=NATIVE, child_id=AGENT) is None

    assert (
        _hook(
            state_dir,
            monkeypatch,
            "child-stop",
            {
                **common,
                "hook_event_name": "SubagentStop",
                "agent_transcript_path": str(
                    tmp_path / "sessions" / f"rollout-{AGENT}.jsonl"
                ),
                "stop_hook_active": False,
                "last_assistant_message": "CHILD-OK",
            },
        )
        == 0
    )
    database = Database.open(state_dir / "state.db")
    try:
        row = database.execute(
            "SELECT state, stop_observed FROM lead_children "
            "WHERE session_id = ? AND child_id = ?",
            (SESSION, AGENT),
        ).fetchone()
    finally:
        database.close()
    assert (str(row["state"]), int(row["stop_observed"])) == ("completed", 1)
