"""INFRA-346: the installed Linear project's numeric-leading ``1ALL`` team
key (e.g. ``1ALL-3275``) must be accepted consistently everywhere a Linear
issue identifier is validated. Per-module coverage lives next to each
validator's own tests (tests/test_manifests.py, tests/test_worktrees.py,
tests/test_channel_hub.py); this file holds only the one regression that
is cross-cutting by nature and that INFRA-345's concurrent native_intent.py
work makes unsafe to add into tests/test_native_intent.py directly.
"""

from __future__ import annotations

from hermes_orchestrator.native_intent import is_hermes_signal


def test_native_work_notice_accepts_a_numeric_leading_team_key() -> None:
    """A complete native notice naming the installed ``1ALL`` team's
    numeric-leading issue key must still be recognized as a generated
    Hermes signal, not fall through to the human-input fence."""

    packet = "a" * 32
    assert is_hermes_signal(f"Work 1ALL-3275 {packet}")
