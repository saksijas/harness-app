"""054 Task 2: the knob registry (core/knobs.py; spec 2026-11-03-054 §2).

Failure modes, written before the code (AGENTS.md):
1. a security or Rule-of-Two setting can be defined as a knob;
2. a knob names a config key that does not exist, or its default is not
   the config's value;
3. `value` returns crew's value while crew is off, the knob is pinned, or
   crew's value is out of bounds or of the wrong type;
4. a pinned knob is registered with its real bounds (crew could step it);
5. crew down during a sync wipes the last values, or one refused knob
   stops the others syncing;
6. a section copy (`section`) differs from `value` for any of its knobs.
"""

import json

import pytest

from switchboard.core import knobs
from tests.crew_fixtures import fake_crew


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def crew_on(config, fake):
    config.settings.crew = fake.settings
    return config


def cache(core, key, value):
    core.set_kv(knobs.CACHE + key, json.dumps({"value": value, "at": "t"}))


def test_the_054_knobs_and_their_bounds(config):
    assert set(knobs.KNOBS) == {
        "agents.ask_per_day", "tasks.retry_limit",
        "compose.context_handoff_percent", "stall_minutes",
        "max_concurrent_runs", "pr_watch.judge_model",
        "helpers.max_per_task", "helpers.max_open_per_task",
        "review.github_rounds",  # 055 Task 1
        "code_graph.rebuild_debounce_s",  # 042 Task 1
        "compose.max_parallel_builders",  # 013
    }  # fmt: skip
    k = knobs.KNOBS
    assert (k["agents.ask_per_day"].min, k["agents.ask_per_day"].max) == (10, 100)
    assert (k["tasks.retry_limit"].min, k["tasks.retry_limit"].max) == (1, 5)
    assert (k["max_concurrent_runs"].min, k["max_concurrent_runs"].max) == (1, 4)
    ho = k["compose.context_handoff_percent"]
    assert (ho.min, ho.max) == (50, 80)
    assert "claude-sonnet-5-5" in k["pr_watch.judge_model"].choices
    for key, knob in k.items():  # every default is in its own bounds
        assert knob.valid(knobs.config_value(config.settings, key)), key
        assert knob.crew_name == f"switchboard.{key}"


@pytest.mark.parametrize(
    "key",
    ["egress.allow_hosts", "sandbox.network", "hooks.pre_run", "connectors.github",
     "grants.max", "permissions.mode", "security.probe", "rule_of_two.enabled",
     "repo_guard.x", "mcp.servers", "crew.enabled", "budget.max_task_cost_usd",
     "worker_user", "codex_worker_user", "tailscale_login", "gh_config_dir",
     "linear_config_dir", "pr_watch.token_cap", "x.secret_name", "x.allow_list",
     "x.deny", "x.auth_mode", "x.trusted", "x.password", "x.api_key",
     "tool_gateway.rate_per_minute", "tool_gateway.max_output_bytes"],
)  # fmt: skip
def test_security_keys_are_never_knobs(key):
    assert knobs.denied(key)
    with pytest.raises(knobs.KnobDenied):
        knobs.define(key, "x", min=1, max=2)


def test_no_registered_knob_is_denied_and_keys_exist(config):
    for key in knobs.KNOBS:
        assert knobs.denied(key) is None, key
    with pytest.raises(ValueError, match="no such setting"):
        knobs.define("tasks.no_such_limit", "x", min=1, max=2)


def test_value_is_configs_while_crew_is_off(core, config):
    cache(core, "tasks.retry_limit", 5)
    assert knobs.value(core, config.settings, "tasks.retry_limit") == 3


def test_value_is_crews_when_on_in_bounds_and_unpinned(core, crew_on):
    s = crew_on.settings
    cache(core, "tasks.retry_limit", 5)
    assert knobs.value(core, s, "tasks.retry_limit") == 5
    cache(core, "tasks.retry_limit", 9)  # out of bounds
    assert knobs.value(core, s, "tasks.retry_limit") == 3
    cache(core, "tasks.retry_limit", "five")  # wrong type
    assert knobs.value(core, s, "tasks.retry_limit") == 3
    cache(core, "tasks.retry_limit", True)  # a bool is not an int here
    assert knobs.value(core, s, "tasks.retry_limit") == 3
    cache(core, "pr_watch.judge_model", "claude-sonnet-5-5")
    assert knobs.value(core, s, "pr_watch.judge_model") == "claude-sonnet-5-5"
    cache(core, "pr_watch.judge_model", "gpt")
    assert knobs.value(core, s, "pr_watch.judge_model") == "claude-haiku-5-5"
    core.set_kv(knobs.CACHE + "tasks.retry_limit", "not json")
    assert knobs.value(core, s, "tasks.retry_limit") == 3


def test_pinned_reads_the_config(core, crew_on):
    cache(core, "tasks.retry_limit", 5)
    knobs.set_pin(core, "tasks.retry_limit", True)
    assert knobs.value(core, crew_on.settings, "tasks.retry_limit") == 3
    knobs.set_pin(core, "tasks.retry_limit", False)
    assert knobs.value(core, crew_on.settings, "tasks.retry_limit") == 5
    with pytest.raises(KeyError):
        knobs.set_pin(core, "worker_user", True)


def test_stall_minutes_follows_silent_minutes(core, crew_on):
    s = crew_on.settings
    assert knobs.config_value(s, "stall_minutes") == s.silent_minutes()
    cache(core, "stall_minutes", 30)
    assert knobs.value(core, s, "stall_minutes") == 30


def test_section_copies_the_knob_values(core, crew_on):
    s = crew_on.settings
    cache(core, "helpers.max_per_task", 5)
    cache(core, "pr_watch.judge_model", "claude-sonnet-5-5")
    h = knobs.section(core, s, "helpers")
    assert h.max_per_task == 5 and h.max_open_per_task == 1
    assert s.helpers.max_per_task == 3  # the config is not changed
    assert knobs.section(core, s, "pr_watch").judge_model == "claude-sonnet-5-5"


async def test_sync_registers_then_reads(core, crew_on, fake):
    got = await knobs.sync(core, crew_on.settings)
    assert got == []
    reg = fake.knobs()
    assert set(reg) == {k.crew_name for k in knobs.KNOBS.values()}
    r = reg["switchboard.tasks.retry_limit"]
    assert (r["value"], r["min"], r["max"]) == (3, 1, 5)
    assert r["signal"] == "switchboard.stops.error_failed"
    assert reg["switchboard.pr_watch.judge_model"]["choices"] == [
        "claude-haiku-5-5", "claude-sonnet-5-5"]  # fmt: skip
    assert reg["switchboard.agents.ask_per_day"]["signal"] is None
    fake.trial("switchboard.tasks.retry_limit", -1)
    await knobs.sync(core, crew_on.settings)
    assert knobs.value(core, crew_on.settings, "tasks.retry_limit") == 2


async def test_pin_is_crews_real_pin(core, crew_on, fake):
    """054 v1.2: crew's own pin (crew 0.1.2), not collapsed bounds. Pinning
    mid-trial ends crew's trial and reverts its value."""
    await knobs.sync(core, crew_on.settings)
    fake.trial("switchboard.tasks.retry_limit", +1)
    knobs.set_pin(core, "tasks.retry_limit", True)
    knobs.set_pin(core, "pr_watch.judge_model", True)
    await knobs.sync(core, crew_on.settings)
    r = fake.knobs()["switchboard.tasks.retry_limit"]
    assert (r["min"], r["max"], r["signal"]) == (1, 5, "switchboard.stops.error_failed")
    assert fake.knobs()["switchboard.pr_watch.judge_model"]["choices"] == [
        "claude-haiku-5-5", "claude-sonnet-5-5"]  # fmt: skip
    assert set(fake.pins()) == {"switchboard.tasks.retry_limit",
                                "switchboard.pr_watch.judge_model"}  # fmt: skip
    assert fake.state["lock"]["switchboard.tasks.retry_limit"] == 3  # reverted
    assert fake.trial("switchboard.tasks.retry_limit", +1) is None
    assert fake.trial("switchboard.pr_watch.judge_model", +1) is None
    assert knobs.value(core, crew_on.settings, "tasks.retry_limit") == 3
    row = next(
        r for r in knobs.rows(core, crew_on.settings) if r.key == "tasks.retry_limit"
    )
    assert row.state == "pinned" and row.trial["outcome"] == "ended"
    assert row.trial["reason"] == "pinned"
    pins = [c for c in fake.commands() if c[:2] == ["knob", "pin"]]
    assert len(pins) == 2
    await knobs.sync(core, crew_on.settings)  # in step: no pin sent again
    assert len([c for c in fake.commands() if c[:2] == ["knob", "pin"]]) == 2
    knobs.set_pin(core, "tasks.retry_limit", False)
    await knobs.sync(core, crew_on.settings, keys=["tasks.retry_limit"])
    assert "switchboard.tasks.retry_limit" not in fake.pins()
    assert fake.trial("switchboard.tasks.retry_limit", +1) == 4


async def test_trial_state_is_cached_and_shown(core, crew_on, fake):
    await knobs.sync(core, crew_on.settings)
    fake.trial("switchboard.tasks.retry_limit", -1)
    await knobs.sync(core, crew_on.settings)
    row = next(
        r for r in knobs.rows(core, crew_on.settings) if r.key == "tasks.retry_limit"
    )
    assert row.state == "on trial" and row.effective == 2
    assert row.trial["outcome"] == "running" and row.trial["old_value"] == 3
    assert row.trial["new_value"] == 2
    assert row.trial["trial_until"] == "2026-11-04T23:00:00+00:00"
    numbers = {"day": "2026-11-04", "trial": {"tokens_per_merged_pr": 700},
               "baseline": {"tokens_per_merged_pr": 1000}}  # fmt: skip
    fake.end_trial("switchboard.tasks.retry_limit", "kept", numbers)
    await knobs.sync(core, crew_on.settings)
    row = next(
        r for r in knobs.rows(core, crew_on.settings) if r.key == "tasks.retry_limit"
    )
    assert row.state == "moved by crew" and row.trial["outcome"] == "kept"
    assert row.trial["numbers"]["trial"]["tokens_per_merged_pr"] == 700
    # one `knob list` reads everything back, not a `knob get` per knob
    assert not [c for c in fake.commands() if c[:2] == ["knob", "get"]]


async def test_crew_down_keeps_the_last_values(core, crew_on, fake):
    await knobs.sync(core, crew_on.settings)
    fake.trial("switchboard.tasks.retry_limit", +1)
    await knobs.sync(core, crew_on.settings)
    fake.set(unavailable=True)
    got = await knobs.sync(core, crew_on.settings)
    assert got and "unavailable" in got[0]
    assert knobs.value(core, crew_on.settings, "tasks.retry_limit") == 4


async def test_one_refused_knob_does_not_stop_the_rest(core, crew_on, fake):
    fake.set(refuse={})
    crew_on.settings.agents.ask_per_day = 5  # below crew's bounds: refused
    got = await knobs.sync(core, crew_on.settings)
    assert any("agents.ask_per_day" in p for p in got)
    assert "switchboard.tasks.retry_limit" in fake.knobs()


def test_rows_say_what_switchboard_knows(core, crew_on):
    s = crew_on.settings
    rows = {r.key: r for r in knobs.rows(core, s)}
    assert rows["tasks.retry_limit"].state == "not synced"
    cache(core, "tasks.retry_limit", 3)
    cache(core, "max_concurrent_runs", 3)
    knobs.set_pin(core, "helpers.max_per_task", True)
    rows = {r.key: r for r in knobs.rows(core, s)}
    assert rows["tasks.retry_limit"].state == "at default"
    assert rows["max_concurrent_runs"].state == "moved by crew"
    assert rows["max_concurrent_runs"].effective == 3
    assert rows["max_concurrent_runs"].default == 2
    assert rows["helpers.max_per_task"].state == "pinned"
    assert rows["helpers.max_per_task"].pinned is True
    s.max_concurrent_runs = 8  # outside 1..4: crew refuses it, never tuned
    rows = {r.key: r for r in knobs.rows(core, s)}
    assert rows["max_concurrent_runs"].state == "default outside bounds"
    assert rows["max_concurrent_runs"].effective == 8
