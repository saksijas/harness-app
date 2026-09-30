"""INFRA-291 slice A: the composite Stop callback's isolation contract.

Every sub-action (cmux's stop/feed/auto-name hooks) must fail
independently, never suppress or reorder the intake decision, and
never be waited on when detached; the intake decision -- computed
exactly once, always last -- is the sole determinant of the outcome.
"""

from __future__ import annotations

import itertools
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.stop_callback import (
    StopCallbackOutcome,
    SubActionResult,
    run_stop_callback,
)

PAYLOAD = b'{"session_id": "s-1", "hook_event_name": "Stop"}'
ALLOW = {"decision": "allow"}
BLOCK = {"decision": "block", "reason": "retrieve packet p-1"}


def _completed(returncode: int, stdout: bytes = b"", stderr: bytes = b""):
    return subprocess.CompletedProcess(
        args=["cmux", "hooks", "claude", "stop"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _ok_runner(argv, *, input, timeout):
    return _completed(0)


def _noop_spawn(argv, payload):
    return None


def _allow_intake(payload: bytes) -> dict[str, object]:
    return dict(ALLOW)


class Recorder:
    """Records call order and every argv/payload handed to a fake."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], bytes]] = []

    def runner(self, argv, *, input, timeout):
        self.calls.append(("stop", list(argv), bytes(input)))
        return _completed(0)

    def spawn(self, argv, payload):
        name = "feed" if "feed" in argv else "auto-name"
        self.calls.append((name, list(argv), bytes(payload)))

    def intake(self, payload: bytes) -> dict[str, object]:
        self.calls.append(("intake", [], bytes(payload)))
        return dict(ALLOW)


def _by_name(outcome: StopCallbackOutcome, name: str) -> SubActionResult:
    matches = [action for action in outcome.sub_actions if action.name == name]
    assert len(matches) == 1, f"expected exactly one {name!r} sub-action"
    return matches[0]


# ---------------------------------------------------------------------
# Each sub-action failure is independent and never touches the decision
# ---------------------------------------------------------------------


def test_stop_nonzero_exit_recorded_intake_still_runs():
    ran = {"intake": False}

    def intake(payload: bytes) -> dict[str, object]:
        ran["intake"] = True
        return dict(ALLOW)

    def runner(argv, *, input, timeout):
        return _completed(1, stderr=b"boom")

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=intake,
        runner=runner,
        spawn_detached=_noop_spawn,
    )

    assert ran["intake"] is True
    assert outcome.decision_json == ALLOW
    stop = _by_name(outcome, "stop")
    assert stop.ran is True
    assert stop.ok is False
    assert "boom" in (stop.detail or "")


def test_stop_timeout_recorded_intake_still_runs():
    def runner(argv, *, input, timeout):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=_allow_intake,
        runner=runner,
        spawn_detached=_noop_spawn,
    )

    stop = _by_name(outcome, "stop")
    assert stop.ran is True
    assert stop.ok is False
    assert "timed out" in (stop.detail or "")
    assert outcome.decision_json == ALLOW


def test_feed_spawn_raising_recorded_intake_still_runs():
    def spawn(argv, payload):
        if "feed" in argv:
            raise OSError("no such binary")

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=_allow_intake,
        runner=_ok_runner,
        spawn_detached=spawn,
    )

    feed = _by_name(outcome, "feed")
    assert feed.ran is True
    assert feed.ok is False
    assert "no such binary" in (feed.detail or "")
    assert outcome.decision_json == ALLOW


def test_auto_name_spawn_raising_recorded_intake_still_runs():
    def spawn(argv, payload):
        if "auto-name" in argv:
            raise OSError("boom")

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=True,
        intake=_allow_intake,
        runner=_ok_runner,
        spawn_detached=spawn,
    )

    auto_name = _by_name(outcome, "auto-name")
    assert auto_name.ran is True
    assert auto_name.ok is False
    assert "boom" in (auto_name.detail or "")
    assert outcome.decision_json == ALLOW


def test_cmux_bin_missing_recorded_intake_still_runs():
    called = {"runner": False, "spawn": False}

    def runner(argv, *, input, timeout):
        called["runner"] = True
        return _completed(0)

    def spawn(argv, payload):
        called["spawn"] = True

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin=None,
        auto_name=True,
        intake=_allow_intake,
        runner=runner,
        spawn_detached=spawn,
    )

    assert called == {"runner": False, "spawn": False}
    stop = _by_name(outcome, "stop")
    feed = _by_name(outcome, "feed")
    auto_name = _by_name(outcome, "auto-name")
    for action in (stop, feed, auto_name):
        assert action.ran is False
        assert action.ok is False
        assert action.detail == "cmux_bin is not set"
    assert outcome.decision_json == ALLOW


# ---------------------------------------------------------------------
# Precedence: the intake decision alone determines the outcome
# ---------------------------------------------------------------------


def test_block_decision_wins_regardless_of_subaction_failures():
    def runner(argv, *, input, timeout):
        return _completed(1)

    def spawn(argv, payload):
        raise OSError("boom")

    def intake(payload: bytes) -> dict[str, object]:
        return dict(BLOCK)

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=True,
        intake=intake,
        runner=runner,
        spawn_detached=spawn,
    )

    assert outcome.decision_json == BLOCK
    assert any(not action.ok for action in outcome.sub_actions)


def test_allow_decision_with_no_work_passes_through():
    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=_allow_intake,
        runner=_ok_runner,
        spawn_detached=_noop_spawn,
    )

    assert outcome.decision_json == ALLOW
    assert all(action.ok for action in outcome.sub_actions)


# ---------------------------------------------------------------------
# Ordering and isolation
# ---------------------------------------------------------------------


def test_stop_runs_before_intake_feed_and_auto_name_are_detached():
    recorder = Recorder()

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=True,
        intake=recorder.intake,
        runner=recorder.runner,
        spawn_detached=recorder.spawn,
    )

    names = [name for name, _argv, _payload in recorder.calls]
    assert names == ["stop", "feed", "auto-name", "intake"]
    assert outcome.decision_json == ALLOW


def test_auto_name_only_spawned_when_enabled():
    recorder = Recorder()

    run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=recorder.intake,
        runner=recorder.runner,
        spawn_detached=recorder.spawn,
    )

    names = [name for name, _argv, _payload in recorder.calls]
    assert names == ["stop", "feed", "intake"]
    assert "auto-name" not in names


def test_auto_name_never_recorded_as_a_subaction_when_disabled():
    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=_allow_intake,
        runner=_ok_runner,
        spawn_detached=_noop_spawn,
    )

    assert all(action.name != "auto-name" for action in outcome.sub_actions)


def test_feed_and_auto_name_never_waited_on_by_a_slow_runner():
    # The runner (SYNC path) is only ever invoked for "stop"; a runner
    # that hangs would time out that call alone -- feed/auto-name never
    # go through `runner` at all, so a slow runner cannot block them.
    calls: list[str] = []

    def runner(argv, *, input, timeout):
        calls.append("runner")
        return _completed(0)

    def spawn(argv, payload):
        calls.append("spawn")

    run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=True,
        intake=_allow_intake,
        runner=runner,
        spawn_detached=spawn,
    )

    assert calls == ["runner", "spawn", "spawn"]


# ---------------------------------------------------------------------
# Payload is passed unmodified to every sub-action and to intake
# ---------------------------------------------------------------------


def test_payload_passed_unmodified_everywhere():
    seen: list[bytes] = []

    def runner(argv, *, input, timeout):
        seen.append(bytes(input))
        return _completed(0)

    def spawn(argv, payload):
        seen.append(bytes(payload))

    def intake(payload: bytes) -> dict[str, object]:
        seen.append(bytes(payload))
        return dict(ALLOW)

    run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=True,
        intake=intake,
        runner=runner,
        spawn_detached=spawn,
    )

    assert seen == [PAYLOAD, PAYLOAD, PAYLOAD, PAYLOAD]


def test_now_clock_is_used_for_durations_when_supplied():
    ticks = itertools.cycle(
        [
            datetime(2026, 1, 1, tzinfo=UTC),
            datetime(2026, 1, 1, 0, 0, 0, 250_000, tzinfo=UTC),
        ]
    )

    def runner(argv, *, input, timeout):
        return _completed(0)

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=_allow_intake,
        runner=runner,
        spawn_detached=_noop_spawn,
        now=lambda: next(ticks),
    )

    stop = _by_name(outcome, "stop")
    assert stop.duration_ms == 250


# ---------------------------------------------------------------------
# Reviewer correction (packet 3): bounded, non-blocking detached
# hand-off -- a real non-reading child cannot hold the callback.
# ---------------------------------------------------------------------


def _write_nonreading_sleeper(path: Path, *, seconds: float = 2.0) -> None:
    """A real child that never reads stdin at all -- a stand-in for a
    hung or misbehaving ``feed``/``auto-name`` cmux sub-action."""

    path.write_text(
        f"#!/bin/sh\nexec {sys.executable} -c 'import time; time.sleep({seconds})'\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


@pytest.mark.parametrize("auto_name", [False, True])
def test_real_nonreading_detached_child_never_blocks_the_decision(
    tmp_path: Path, auto_name: bool
) -> None:
    """A real child that never reads stdin (``sleep``-alike), handed a
    payload larger than a pipe's capacity (1 MiB), must never block
    this callback: the intake decision completes within a short bound
    while the child stays blocked (asleep, having never touched its
    stdin) -- proven independently for the ``feed`` sub-action alone
    (``auto_name=False``) and together with ``auto-name``
    (``auto_name=True``)."""

    sleeper = tmp_path / "nonreading-sleeper"
    _write_nonreading_sleeper(sleeper, seconds=2.0)
    large_payload = PAYLOAD + b"x" * (1024 * 1024)  # > any OS pipe buffer

    intake_calls: list[bytes] = []

    def intake(payload: bytes) -> dict[str, object]:
        intake_calls.append(bytes(payload))
        return dict(ALLOW)

    tmp_dir = tmp_path / "state" / "tmp"

    started = time.monotonic()
    outcome = run_stop_callback(
        payload=large_payload,
        cmux_bin=str(sleeper),
        auto_name=auto_name,
        intake=intake,
        runner=_ok_runner,  # the SYNC `stop` sub-action stays fast/fake
        tmp_dir=tmp_dir,
        # spawn_detached is left at its REAL default -- this is the
        # exact production hand-off under test.
    )
    elapsed = time.monotonic() - started

    assert elapsed < 0.5, f"the callback blocked for {elapsed:.3f}s"
    assert outcome.decision_json == ALLOW
    # Exactly one intake invocation, with the payload preserved byte
    # for byte -- neither hanging detached child altered or duplicated
    # it.
    assert intake_calls == [large_payload]
    # No orphaned temp file survives the hand-off: the child inherited
    # its own open descriptor before the path was unlinked.
    assert list(tmp_dir.glob("hermes-stop-callback-*")) == []


def test_real_nonreading_detached_child_leaves_no_pipe_for_the_parent(
    tmp_path: Path,
) -> None:
    """Equivalent proof at the sub-action level: the ``feed`` action's
    own outcome is recorded ``ok`` (the hand-off itself succeeded --
    spawning and detaching the child), independent of whether the
    child ever reads or exits."""

    sleeper = tmp_path / "nonreading-sleeper-2"
    _write_nonreading_sleeper(sleeper, seconds=2.0)
    large_payload = PAYLOAD + b"y" * (1024 * 1024)

    outcome = run_stop_callback(
        payload=large_payload,
        cmux_bin=str(sleeper),
        auto_name=False,
        intake=_allow_intake,
        runner=_ok_runner,
        tmp_dir=tmp_path / "tmp",
    )

    feed = _by_name(outcome, "feed")
    assert feed.ran is True
    assert feed.ok is True


# ---------------------------------------------------------------------
# Stop hook JSON contract (INFRA-291 live-acceptance continuation)
#
# ``run_stop_callback`` itself never prints anything -- it is
# ``hermes_orchestrator.cli._stop_callback_cmd`` that decides what
# reaches stdout vs. stderr from ``outcome.decision_json``. This
# module never filters or alters that decision (every case below
# passes the intake's own dict through unchanged, exactly like
# ``test_allow_decision_with_no_work_passes_through`` and
# ``test_block_decision_wins_regardless_of_subaction_failures`` above
# already prove); these tests instead pin the small pure
# classification the CLI layer applies on top of it, so the printing
# behavior stays provably correct without needing the full CLI
# process wiring (``tests/test_cli.py`` covers that end to end).
# ---------------------------------------------------------------------

CHANNEL_IN_FLIGHT_ALLOW = {
    "decision": "allow",
    "no_offer": "channel_in_flight",
    "close_reason": None,
    "pending": 1,
    "recover": None,
}
CHANNEL_NOT_REGISTERED_ALLOW = {
    "decision": "allow",
    "no_offer": "channel_not_registered",
    "close_reason": "hub_stopped",
    "pending": 2,
    "recover": ["hermes-orchestrator", "restore-channel"],
}


@pytest.mark.parametrize(
    "no_offer_decision", [CHANNEL_IN_FLIGHT_ALLOW, CHANNEL_NOT_REGISTERED_ALLOW]
)
def test_no_offer_decisions_pass_through_run_stop_callback_unchanged(
    no_offer_decision: dict[str, object],
) -> None:
    """A ``channel_in_flight``/``channel_not_registered`` no-offer is
    an ALLOW carrying diagnostic fields -- ``run_stop_callback`` hands
    it back exactly as the intake produced it; it is the CLI layer's
    job (never this module's) to keep those extra fields off stdout."""

    outcome = run_stop_callback(
        payload=PAYLOAD,
        cmux_bin="cmux",
        auto_name=False,
        intake=lambda _payload: dict(no_offer_decision),
        runner=_ok_runner,
        spawn_detached=_noop_spawn,
    )

    assert outcome.decision_json == no_offer_decision
    assert outcome.decision_json["decision"] == "allow"


def test_is_block_decision_classifies_the_closed_set() -> None:
    from hermes_orchestrator.cli import _is_block_decision

    assert _is_block_decision(None) is False
    assert _is_block_decision(ALLOW) is False
    assert _is_block_decision(CHANNEL_IN_FLIGHT_ALLOW) is False
    assert _is_block_decision(CHANNEL_NOT_REGISTERED_ALLOW) is False
    assert _is_block_decision(BLOCK) is True


def test_print_intake_stderr_diagnostics_is_silent_for_a_bare_allow(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The ordinary "nothing offerable" shape (``decision_json is
    None``) and a bare allow with no ``text_line`` (default, non-json)
    print nothing at all, on either stream -- the quiet-by-default
    no-op every allow/no-offer Stop must be."""

    from hermes_orchestrator.cli import (
        _IntakePollDecision,
        _print_intake_stderr_diagnostics,
    )

    _print_intake_stderr_diagnostics(
        _IntakePollDecision(decision_json=None, text_line=None),
        json_output=False,
    )
    _print_intake_stderr_diagnostics(
        _IntakePollDecision(decision_json=None, text_line=None), json_output=True
    )
    _print_intake_stderr_diagnostics(
        _IntakePollDecision(decision_json=ALLOW, text_line=None), json_output=False
    )

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_print_intake_stderr_diagnostics_never_writes_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Whatever diagnostic form is printed -- the plain-text line by
    default, the JSON form under ``--json`` -- it goes to stderr only,
    never stdout, for every no-offer reason."""

    from hermes_orchestrator.cli import (
        _IntakePollDecision,
        _print_intake_stderr_diagnostics,
    )

    text_line = "no_offer=channel_in_flight close_reason=None pending=1 recover=None"

    _print_intake_stderr_diagnostics(
        _IntakePollDecision(
            decision_json=CHANNEL_IN_FLIGHT_ALLOW, text_line=text_line
        ),
        json_output=False,
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == text_line

    _print_intake_stderr_diagnostics(
        _IntakePollDecision(
            decision_json=CHANNEL_NOT_REGISTERED_ALLOW, text_line=text_line
        ),
        json_output=True,
    )
    captured = capsys.readouterr()
    assert captured.out == ""
    assert json.loads(captured.err) == CHANNEL_NOT_REGISTERED_ALLOW
