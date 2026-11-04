"""057 Task 6 (D5, D6): a routine task wake's session is slim and cheap.

Ways it can fail, written down before the code:
1. the slim twin still loads connectors or installs, or keeps the user
   egress (130k tokens per call, live);
2. it changes the parent brain, or its model leaks into the chat;
3. an operator answer, plan approval or resume gets the cheap model (it
   is slim too: the composed-task tools only, no connectors);
4. frugal mode is ignored, or an empty wake model is used as a model;
5. the measured task-wake prompt is not far under 60k tokens.
"""

from pathlib import Path
from types import SimpleNamespace

from switchboard.compose import wakes
from switchboard.config import ComposeSettings, ConnectorsSettings, Settings
from switchboard.orchestrator.agent import WakeEvent
from tests.test_compose_fresh_user import MCP, RO, brain


def test_a_slim_twin_loads_no_connector_and_keeps_the_parent(tmp_path):
    b = brain(
        tmp_path,
        connectors=ConnectorsSettings(claude=["Linear", "Slack"]),
        approvals=SimpleNamespace(core=None),
        egress=MCP,
        egress_ro=RO,
    )
    full = b.ephemeral("task_event")
    assert full.connectors_on() and full.egress is MCP  # 031 Task 4, as built
    slim = b.ephemeral("task_event", model="claude-sonnet-5-5", slim=True)
    assert not slim.connectors_on() and slim.egress is RO
    assert slim.options(None).model == "claude-sonnet-5-5"
    assert slim.options(None).strict_mcp_config is True
    assert b.model == "claude-opus-5-5" and b.connectors_on() and b.egress is MCP


def _settings(**kw) -> SimpleNamespace:
    s = Settings.model_construct(
        orchestrator_wake_model=kw.pop("model", "claude-sonnet-5-5"),
        compose=ComposeSettings(**kw),
    )
    return s


class _Core:
    def __init__(self, mode: str = "normal") -> None:
        self.mode = mode

    def get_kv(self, key: str) -> str | None:
        if key == "spend.budget_mode":
            return self.mode
        if key == "spend.budget_config":
            return '{"mode": "normal", "frugal_model": "claude-haiku-5-5"}'
        return None


def _event(reason: str) -> WakeEvent:
    return WakeEvent("task_event", "x", task_ids=("t_1",), reason=reason)


def test_routine_wakes_get_the_wake_model_and_slim():
    s = _settings()
    assert wakes.wake_choice(_Core(), s, _event("compose.wait_met")) == (
        "claude-sonnet-5-5", True
    )  # fmt: skip
    for urgent in ("compose.answered", "compose.resume"):  # the model kept
        assert wakes.wake_choice(_Core(), s, _event(urgent)) == (None, True)
    assert wakes.wake_choice(_Core(), s, WakeEvent("user_message", "hi")) == (
        None, False
    )  # fmt: skip


def test_frugal_uses_the_frugal_model_and_switches_turn_back():
    s = _settings()
    got = wakes.wake_choice(_Core("frugal"), s, _event("compose.wait_met"))
    assert got == ("claude-haiku-5-5", True)
    off = _settings(model=None, wake_slim=False)
    assert wakes.wake_choice(_Core(), off, _event("compose.wait_met")) == (
        None, False
    )  # fmt: skip


def test_a_task_wake_prompt_is_far_under_60k_tokens(tmp_path):
    from switchboard.config import RepoConfig

    repos = [RepoConfig(alias="app", path=Path("/repos/app"))]
    prefix = wakes.prefix_tokens(repos)
    assert 1_000 < prefix < 10_000, prefix
    assert prefix + wakes.tokens("x" * 40_000) < 60_000
