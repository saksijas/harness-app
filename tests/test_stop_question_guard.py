"""INFRA-619: the Stop-on-question guard, through the real hook entry points.

The guard is an extension of the existing Stop paths -- ``stop-callback``
(the seat's composite Stop hook) and ``child-stop`` (SubagentStop) -- so
every test drives ``cli.main`` with the hook payload on stdin, over a
fake JSONL transcript, exactly as Claude Code runs them.
"""

from __future__ import annotations

import json
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator import cli as cli_module
from hermes_orchestrator.stop_question_guard import CONFIRM_TOKEN
from tests.test_cli import (
    _FakeHookStdin,
    base_arguments,
    hook_invoke,
    invoke,
)

SESSION = "5e551011-6120-4619-8619-000000000619"


@pytest.fixture(autouse=True)
def _unmanaged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CMUX_CLAUDE_HOOKS_DISABLED", raising=False)


def _assistant(text: str) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": text}],
            },
        }
    )


def _tool_call() -> str:
    return json.dumps(
        {
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}
                ],
            },
        }
    )


def _user(text: str) -> str:
    return json.dumps({"type": "user", "message": {"role": "user", "content": text}})


def _transcript(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "transcript.jsonl"
    path.write_text("\n".join(lines) + "\n")
    return path


def _stop(
    monkeypatch: pytest.MonkeyPatch,
    configured_repo: tuple[Path, Path],
    transcript: Path,
    **extra: object,
):
    monkeypatch.setattr(
        cli_module,
        "_intake_poll_decision",
        lambda args, payload=None: cli_module._IntakePollDecision(
            decision_json=None, text_line=None
        ),
    )
    payload = {
        "session_id": SESSION,
        "hook_event_name": "Stop",
        "transcript_path": str(transcript),
        **extra,
    }
    monkeypatch.setattr(
        cli_module.sys, "stdin", _FakeHookStdin(json.dumps(payload).encode())
    )
    return invoke([*base_arguments(configured_repo), "stop-callback"])


@pytest.mark.parametrize(
    ("ending", "kind"),
    [
        ("Done with the port.\n\nWhich approach do you prefer?", "question"),
        ("Tests pass.\n\nShall I open the follow-up now.", "offer"),
        ("All green. Want me to push it", "offer"),
        ("Would you like me to rebase first.", "offer"),
        ("Options:\n1. Squash (Recommended)\n2. Keep commits", "recommended"),
    ],
)
def test_trailing_question_offer_or_recommended_blocks_once(
    ending: str,
    kind: str,
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    transcript = _transcript(tmp_path, _user("go"), _assistant(ending))

    first = _stop(monkeypatch, configured_repo, transcript)

    assert first.exit_code == 0
    decision = json.loads(first.stdout)
    assert decision["decision"] == "block"
    assert CONFIRM_TOKEN in decision["reason"]
    assert "decision request" in decision["reason"]
    state_files = list((configured_repo[1] / "stop-guard").glob("*.json"))
    assert len(state_files) == 1

    # The identical ending is never blocked twice (state file guard),
    # even when stop_hook_active is not propagated.
    second = _stop(monkeypatch, configured_repo, transcript)
    assert second.exit_code == 0
    assert second.stdout == ""


def test_stop_hook_active_passes(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    transcript = _transcript(tmp_path, _assistant("Shall I continue?"))

    result = _stop(monkeypatch, configured_repo, transcript, stop_hook_active=True)

    assert result.stdout == ""
    assert not (configured_repo[1] / "stop-guard").exists()


def test_confirm_token_passes(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    transcript = _transcript(
        tmp_path, _assistant(f"Nothing left to do. Anything else? {CONFIRM_TOKEN}")
    )

    result = _stop(monkeypatch, configured_repo, transcript)

    assert result.stdout == ""


@pytest.mark.parametrize(
    "ending",
    [
        "Implemented and pushed abc123. Nothing open.",
        'Why it failed: the hook asked "what now?" internally, then exited.',
        "Result:\n```\nwhat is this?\n```",
        "",
    ],
)
def test_normal_ending_passes(
    ending: str,
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    transcript = _transcript(
        tmp_path, _assistant("Shall I?"), _tool_call(), _assistant(ending)
    )

    result = _stop(monkeypatch, configured_repo, transcript)

    assert result.stdout == ""


def test_last_assistant_message_in_payload_needs_no_transcript(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    result = _stop(
        monkeypatch,
        configured_repo,
        tmp_path / "missing.jsonl",
        last_assistant_message="Want me to continue?",
    )

    assert json.loads(result.stdout)["decision"] == "block"


def test_unreadable_transcript_fails_open(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    result = _stop(monkeypatch, configured_repo, tmp_path / "missing.jsonl")

    assert result.exit_code == 0
    assert result.stdout == ""


def test_away_window_nudges_harder(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    state_dir = configured_repo[1]
    (state_dir / "stop-guard").mkdir(parents=True)
    until = datetime.now(UTC) + timedelta(hours=2)
    (state_dir / "stop-guard" / "away-until").write_text(until.isoformat())
    transcript = _transcript(tmp_path, _assistant("Shall I go on?"))

    result = _stop(monkeypatch, configured_repo, transcript)

    assert "away from the keyboard" in json.loads(result.stdout)["reason"]


def test_large_transcript_is_streamed_in_bounded_memory(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    filler = _user("x" * 4000)
    chatter = _assistant("working " + "y" * 4000)
    path = tmp_path / "large.jsonl"
    with path.open("w") as handle:
        for index in range(6000):
            handle.write((filler if index % 2 else chatter) + "\n")
        handle.write(_assistant("Done.\n\nShall I merge it?") + "\n")
    assert path.stat().st_size > 20 * 1024 * 1024

    tracemalloc.start()
    try:
        result = _stop(monkeypatch, configured_repo, path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert json.loads(result.stdout)["decision"] == "block"
    assert peak < 4 * 1024 * 1024, peak


def test_child_stop_blocks_a_trailing_question_once_and_settles_nothing(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    agent_transcript = tmp_path / "agent-a1.jsonl"
    agent_transcript.write_text(_assistant("Should I also fix the flaky test?") + "\n")
    payload = {
        "session_id": SESSION,
        "agent_id": "a1",
        "hook_event_name": "SubagentStop",
        "agent_transcript_path": str(agent_transcript),
    }
    arguments = ["--state-dir", str(configured_repo[1]), "child-stop"]

    first = hook_invoke(monkeypatch, arguments, payload)
    assert json.loads(first.stdout)["decision"] == "block"

    second = hook_invoke(monkeypatch, arguments, {**payload, "stop_hook_active": True})
    assert second.stdout == ""
