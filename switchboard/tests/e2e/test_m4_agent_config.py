# switchboard/tests/e2e/test_m4_agent_config.py (stub; Task 21 replaces the body)
"""Agent-config gate (spec §17 scenario 12; §4.4).

Failure modes: a candidate changing `.codex/config.toml` reviewed or published
without the operator's approval; deny not becoming a correction (with its
revert packet); a deny at the cap extending the cap silently instead of
raising the cap question again (plan review, unattended)."""

import pytest

ARTIFACT_KEYS = (
    "m4_agent_config",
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
def test_m4_agent_config(tmp_path, monkeypatch):
    # the build commits .codex/config.toml
    # after validation: an approval question naming the path
    # no review run yet (World.fake('codex').started == [])
    # deny -> correction build with the revert packet q.../c1, cycles_used == 1
    # the builder reverts; c2 has no agent-config paths; review proceeds
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_agent_config_allow(tmp_path, monkeypatch):
    # world B: allow -> the review starts on c1
    pytest.fail("not built yet")


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 21")
def test_m4_agent_config_deny_at_cap(tmp_path, monkeypatch):
    # world C: cycles_used == cycle_cap when the operator denies
    # -> the cap question is raised again; cycle_cap unchanged
    pytest.fail("not built yet")
