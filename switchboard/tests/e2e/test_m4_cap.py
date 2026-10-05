# switchboard/tests/e2e/test_m4_cap.py (stub; Task 21 replaces the body)
"""Cap reached (spec §17 scenario 6; D4, D12, §7.4).

Failure modes: a sixth correction cycle starting without the operator; the cap
question missing an action or the unresolved packets; `manual` publishing
anything; `publish_draft` opening a second PR, a ready PR, or a body that does
not say "Not approved by review"; a draft publishing agent-config changes
nobody allowed (plan review I6)."""

import pytest

ARTIFACT_KEYS = (
    "m4_cap",
    (
        "worlds",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_cap(tmp_path, monkeypatch):
    # delivery.max_correction_cycles 5; five corrections_required reviews
    # the 6th review still requires corrections -> the cap question
    #   (four actions, packets listed, Telegram button 'Publish draft (not approved)')
    # world A: one_more_cycle -> cycle_cap 6, a correction build, approval, normal PR
    # world B: manual -> workflow manual, task draft, no ops, prs() == [],
    #   /queue accepted (Claude run in the build worktree; lock per worktree)
    # world C: publish_draft -> one draft PR, body starts
    #   '> **Not approved by review.**', unresolved packets with file:line,
    #   ops push/pr succeeded with receipts (not_approved: true), delivered,
    #   the notice says 'draft, not approved'
    # world D: last candidate changed .codex/config.toml -> the cap question lists
    #   it; publish_draft raises the agent-config question first (no op rows);
    #   allow -> one draft PR whose body lists .codex/config.toml
    # write_artifact('m4_cap')
    pytest.fail("not built yet")
