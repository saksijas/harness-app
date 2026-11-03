"""056 Task 3: budget mode (spec 2026-11-03-056 D12).

Failure modes, written before the code (AGENTS.md):
1. frugal leaves a helper, the judge, the labeller or Ask on the expensive
   model, or changes a builder's model;
2. frugal still lets a spare-quota job start (backlog, Scout, labelling, UX);
3. wild does not open the window earlier or past 85 % used, or opens it with
   a stale or missing reading;
4. the Home override is lost, or "use config" does not go back to config;
5. a bad mode reaches the kv, or budget_mode is not flagged SENSITIVE;
6. the caps are on by default.
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.config import BudgetSettings, ImproveSettings
from switchboard.core import account_state, capacity, spend
from switchboard.core.account_state import UsageWindow
from switchboard.core.config_changes import SENSITIVE, _under
from switchboard.improve.spare import spare_reason
from switchboard.jobs import spare_quota

T0 = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def c(core, config):
    core.clock = Clock()
    capacity.sync_accounts(core, config.accounts)
    return core


def weekly(core, alias, used, reset_in):
    account_state.record_usage(
        core, alias, [UsageWindow("weekly", used, T0 + reset_in)]
    )


def test_defaults_off_and_normal(config):
    b = BudgetSettings()
    assert (b.daily_usd, b.weekly_usd, b.frugal_model) == (0, 0, "claude-haiku-5-5")
    assert config.settings.budget_mode == "normal"
    assert _under("budget_mode", SENSITIVE) is not None
    assert _under("budget.daily_usd", SENSITIVE) is not None


def test_mode_from_config_then_home_override(c, config):
    spend.remember_config(c, config.settings)
    assert spend.mode(c) == "normal" and spend.mode_source(c) == "config"
    config.settings.budget_mode = "wild"
    spend.remember_config(c, config.settings)
    assert spend.mode(c) == "wild"
    spend.set_mode(c, "frugal", by="operator", via="web")
    assert spend.mode(c) == "frugal" and spend.mode_source(c) == "home"
    spend.set_mode(c, None, by="operator", via="web")  # use config
    assert spend.mode(c) == "wild"
    with pytest.raises(ValueError):
        spend.set_mode(c, "cheap", by="operator", via="web")
    kinds = [r["kind"] for r in c.conn.execute(
        "SELECT kind FROM events WHERE kind = 'spend.mode_changed'")]  # fmt: skip
    assert len(kinds) == 2


def test_frugal_gives_the_cheaper_model(c, config):
    config.settings.budget.frugal_model = "claude-haiku-5-5"
    spend.remember_config(c, config.settings)
    assert spend.model_for(c, "claude-sonnet-5-5") == "claude-sonnet-5-5"
    spend.set_mode(c, "frugal", by="operator", via="web")
    assert spend.model_for(c, "claude-sonnet-5-5") == "claude-haiku-5-5"
    spend.set_mode(c, "wild", by="operator", via="web")
    assert spend.model_for(c, "claude-sonnet-5-5") == "claude-sonnet-5-5"


def test_window_limits():
    assert spend.window_limits("frugal") is None
    assert spend.window_limits("normal") == (timedelta(hours=24), 85.0)
    assert spend.window_limits("wild") == (timedelta(days=7), 100.0)


def test_spare_window_follows_the_mode(c, config):
    spend.remember_config(c, config.settings)
    improve = ImproveSettings()
    weekly(c, "claude-a", 90, timedelta(days=3))  # 3 days out, 90 % used
    weekly(c, "claude-b", 90, timedelta(days=3))
    assert spare_reason(c, improve, "claude-a", T0, 0.01) == "no spare quota"
    assert spare_quota.open_account(c, T0, "claude", 95) is None
    spend.set_mode(c, "wild", by="operator", via="web")
    assert spare_reason(c, improve, "claude-a", T0, 0.01) is None
    assert spare_quota.open_account(c, T0, "claude", 95) is not None
    spend.set_mode(c, "frugal", by="operator", via="web")
    weekly(c, "claude-a", 10, timedelta(hours=2))  # spare in any other mode
    assert spare_reason(c, improve, "claude-a", T0, 0.01) == "budget mode frugal"
    assert spare_quota.open_account(c, T0, "claude", 95) is None


def test_wild_still_needs_a_fresh_reading(c, config):
    spend.remember_config(c, config.settings)
    spend.set_mode(c, "wild", by="operator", via="web")
    weekly(c, "claude-a", 10, timedelta(days=3))
    c.clock.t = T0 + timedelta(hours=7)  # the reading is 7 h old
    assert spare_reason(c, ImproveSettings(), "claude-a", c.clock.t, 0.01) == (
        "no spare quota"
    )
