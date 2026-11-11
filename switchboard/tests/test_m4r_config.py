"""M4R Task 1: heartbeat, budget and hook settings (M4R spec §7.3, §8, §9;
R14, R16, R17, R19; H1-H4).

Failure modes, written before the code (AGENTS.md):

Heartbeat (`switchboard.yaml` `heartbeat:`):
1. the defaults differ from spec §8;
2. `tool_idle_minutes >= tool_max_minutes` or `loop_distinct_max >=
   loop_window` loads (a tool could never be judged hung, a loop never
   seen), or the error does not name both fields;
3. a bound is not enforced: `silent_minutes` under 5, `git_probe_seconds`
   outside 15-600, `session_gone_seconds` under 10;
4. `silent_minutes` None does not fall back to `stall_minutes` (20 by
   default, or the operator's own value), or a set value does not win.

Budget (`budget:`):
5. the defaults differ from spec §7.3; a negative cap or price loads;
   `extend_percent` outside 10-500 loads; `0` (a cap turned off) is refused;
   an unknown key inside `codex_usd_per_mtok` loads.

Workspace hooks (`repos.yaml` `hooks:`, H4):
6. a shell string (`run: "make x"`), an empty argv word, a NUL, more than 64
   words, a `cwd` of `../x`, `.git`, `a/.git/b` or an absolute path, an
   unknown phase, a bad name or a timeout outside 1-3600 loads;
7. `is_fatal` does not follow `DEFAULT_FATAL` when `fatal` is unset (setup
   and the push gate fatal, after_run and before_remove not), or ignores the
   operator's explicit flag;
8. two hooks with one name in a repo, or 21 hooks, load; a repo without
   `hooks:` does not load with none.

Event hooks (`switchboard.yaml` `hooks.events`, R19):
9. a relative `command` loads; `fatal: true` on a terminal event
   (delivered, cancelled, failed), alone or mixed with a stoppable one,
   loads, or the error is not the spec's text; `fatal: true` on stalled /
   cap_reached / question is refused; an empty or unknown `on` loads;
10. the spec's own YAML (`on: [...]`, unquoted) does not load: PyYAML reads
    the key `on` as the boolean true (YAML 1.1), like `mode: off` is false;
11. more than 20 event hooks, or two with one name, load.

Strictness and compatibility:
12. an unknown key under `heartbeat:`, `budget:`, `hooks:`, a hook entry or
    an event entry loads (extra forbid, like M4's nested models); an unknown
    top-level repo key stops loading (RepoConfig keeps `extra="ignore"`);
13. a config without any M4R key (every existing switchboard.yaml and
    repos.yaml, config.example) does not load with the defaults; two
    Settings share one mutable default list;
14. the phase and event constants drift from the models' Literals, or
    FATAL_EVENTS is not a subset of HOOK_EVENTS.
"""

import re
import typing
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import (
    DEFAULT_FATAL,
    EVENT_HOOK_NOT_FATAL,
    FATAL_EVENTS,
    HOOK_EVENTS,
    HOOK_PHASES,
    BudgetSettings,
    CodexPrices,
    EventHook,
    HeartbeatSettings,
    HooksSettings,
    RepoConfig,
    Settings,
    WorkspaceHook,
    load_config,
)

EXAMPLE = Path(__file__).parent.parent / "config.example"
BASE = "db_path: /x/sb.db\nworktree_root: /x/wt\ntailscale_login: me@x\n"
FATAL_TEXT = (
    "event hooks on delivered/cancelled/failed report; they cannot stop work (M4R)"
)


def settings(**kw) -> Settings:
    return Settings(db_path=Path("/s/sb.db"), worktree_root=Path("/w"),
                    tailscale_login="me", **kw)  # fmt: skip


def _dir(tmp_path: Path, extra: str = "", repos: str = "repos: []\n") -> Path:
    (tmp_path / "switchboard.yaml").write_text(BASE + extra)
    (tmp_path / "accounts.yaml").write_text("accounts: []\n")
    (tmp_path / "repos.yaml").write_text(repos)
    return tmp_path


def hook(**kw) -> dict:
    return {"name": "bootstrap", "phase": "after_create", "run": ["make", "x"]} | kw


# --- heartbeat ---------------------------------------------------------------


def test_heartbeat_defaults_are_spec_8():  # (1)
    h = HeartbeatSettings()
    assert h.model_dump() == {
        "silent_minutes": None,
        "no_progress_minutes": 45,
        "loop_window": 12,
        "loop_distinct_max": 2,
        "tool_idle_minutes": 15,
        "tool_max_minutes": 90,
        "session_gone_seconds": 120,
        "session_start_seconds": 300,  # Pair Task 11 (Task 18's field)
        "git_probe_seconds": 60,
        "auto_restart": True,
        "notify_first_stall": False,  # Pair Task 4 (noise fix 9)
    }
    assert settings().heartbeat == h


@pytest.mark.parametrize(
    "kw, first, second",
    [
        ({"tool_idle_minutes": 90, "tool_max_minutes": 90},
         "tool_idle_minutes", "tool_max_minutes"),
        ({"tool_idle_minutes": 100, "tool_max_minutes": 90},
         "tool_idle_minutes", "tool_max_minutes"),
        ({"loop_distinct_max": 12, "loop_window": 12},
         "loop_distinct_max", "loop_window"),
        ({"loop_distinct_max": 13, "loop_window": 12},
         "loop_distinct_max", "loop_window"),
    ],
)  # fmt: skip
def test_heartbeat_orderings_name_both_fields(kw, first, second):  # (2)
    with pytest.raises(ValidationError) as exc:
        HeartbeatSettings(**kw)
    text = str(exc.value)
    assert f"heartbeat.{first}" in text and f"heartbeat.{second}" in text


def test_heartbeat_orderings_just_inside_load():  # (2)
    h = HeartbeatSettings(
        tool_idle_minutes=89, tool_max_minutes=90, loop_distinct_max=11
    )
    assert (h.tool_idle_minutes, h.loop_distinct_max) == (89, 11)


@pytest.mark.parametrize(
    "kw",
    [
        {"silent_minutes": 4},
        {"silent_minutes": 1441},
        {"no_progress_minutes": 4},
        {"git_probe_seconds": 14},
        {"git_probe_seconds": 601},
        {"session_gone_seconds": 9},
        {"loop_window": 3},
        {"loop_distinct_max": 0},
        {"tool_idle_minutes": 0},
        {"tool_max_minutes": 4},
    ],
)
def test_heartbeat_bounds(kw):  # (3)
    with pytest.raises(ValidationError):
        HeartbeatSettings(**kw)


def test_silent_minutes_falls_back_to_stall_minutes():  # (4)
    assert settings().silent_minutes() == 20
    assert settings(stall_minutes=30).silent_minutes() == 30
    assert (
        settings(stall_minutes=30, heartbeat={"silent_minutes": 7}).silent_minutes()
        == 7
    )
    assert settings(heartbeat={"silent_minutes": 25}).silent_minutes() == 25


# --- budget ------------------------------------------------------------------


def test_budget_defaults_are_spec_7_3():  # (5)
    b = BudgetSettings()
    assert b.model_dump() == {
        "max_task_minutes": 180,
        "max_task_tokens": 20_000_000,
        "max_task_cost_usd": 60.0,
        "extend_percent": 50,
        "codex_usd_per_mtok": None,
        # 056 D10 (caps, 0 = off) and D12 (budget_mode frugal's model)
        "daily_usd": 0.0,
        "weekly_usd": 0.0,
        "frugal_model": "claude-haiku-5-5",
    }
    assert settings().budget == b


@pytest.mark.parametrize(
    "kw",
    [
        {"max_task_minutes": -1},
        {"max_task_tokens": -1},
        {"max_task_cost_usd": -0.01},
        {"extend_percent": 9},
        {"extend_percent": 501},
        {"codex_usd_per_mtok": {"input": -1, "cached_input": 0, "output": 1}},
        {"codex_usd_per_mtok": {"input": 1, "output": 1}},  # all three needed
        {"codex_usd_per_mtok": {"input": 1, "cached_input": 0, "output": 1,
                                "reasoning": 1}},
    ],
)  # fmt: skip
def test_budget_bounds(kw):  # (5)
    with pytest.raises(ValidationError):
        BudgetSettings(**kw)


def test_budget_zero_turns_a_cap_off_and_prices_load():  # (5)
    b = BudgetSettings(
        max_task_minutes=0,
        max_task_tokens=0,
        max_task_cost_usd=0,
        codex_usd_per_mtok={"input": 1.25, "cached_input": 0.125, "output": 10.0},
    )
    assert (b.max_task_minutes, b.max_task_tokens, b.max_task_cost_usd) == (0, 0, 0)
    assert b.codex_usd_per_mtok == CodexPrices(
        input=1.25, cached_input=0.125, output=10.0
    )


# --- workspace hooks ---------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {"run": "make x"},  # a shell string, never split
        {"run": []},
        {"run": ["make", ""]},
        {"run": ["make", "a\0b"]},
        {"run": ["x" * 1001]},
        {"run": ["w"] * 65},
        {"cwd": "../x"},
        {"cwd": "a/../../x"},
        {"cwd": ".git"},
        {"cwd": "a/.GIT/b"},
        {"cwd": "/abs"},
        {"cwd": "~/x"},
        {"cwd": ""},
        {"phase": "after_publish"},
        {"phase": "event:stalled"},
        {"name": "Bootstrap"},
        {"name": "-x"},
        {"name": "a" * 33},
        {"timeout_seconds": 0},
        {"timeout_seconds": 3601},
        {"fatal": "sometimes"},
    ],
)
def test_workspace_hook_refusals(kw):  # (6)
    with pytest.raises(ValidationError):
        WorkspaceHook(**hook(**kw))


def test_workspace_hook_defaults_and_cwd_folding():  # (6)
    h = WorkspaceHook(**hook())
    assert (h.cwd, h.timeout_seconds, h.fatal) == (".", 600, None)
    assert WorkspaceHook(**hook(cwd="./web//app")).cwd == "web/app"
    assert WorkspaceHook(**hook(run=["w"] * 64, timeout_seconds=3600)).run == ["w"] * 64


@pytest.mark.parametrize("phase", HOOK_PHASES)
def test_is_fatal_follows_the_phase_default_and_the_flag(phase):  # (7)
    assert WorkspaceHook(**hook(phase=phase)).is_fatal is DEFAULT_FATAL[phase]
    assert WorkspaceHook(**hook(phase=phase, fatal=True)).is_fatal is True
    assert WorkspaceHook(**hook(phase=phase, fatal=False)).is_fatal is False


def test_default_fatal_is_the_reviewers_policy():  # (7) spec §9.2
    assert DEFAULT_FATAL == {
        "after_create": True,
        "before_run": True,
        "before_publish": True,
        "after_run": False,
        "before_remove": False,
    }


def test_repo_hook_names_unique_and_at_most_20():  # (8)
    base = {"alias": "app", "path": "/srv/app"}
    assert RepoConfig.model_validate(base).hooks == []
    with pytest.raises(ValidationError, match="unique"):
        RepoConfig.model_validate(base | {"hooks": [hook(), hook(phase="after_run")]})
    twenty = [hook(name=f"h{i}") for i in range(20)]
    assert len(RepoConfig.model_validate(base | {"hooks": twenty}).hooks) == 20
    with pytest.raises(ValidationError):
        RepoConfig.model_validate(base | {"hooks": [*twenty, hook(name="h20")]})


def test_repo_hooks_load_from_repos_yaml(tmp_path):  # (8)
    d = _dir(
        tmp_path,
        repos=(
            "repos:\n"
            "  - alias: app\n"
            "    path: /srv/app\n"
            "    hooks:\n"
            "      - name: bootstrap\n"
            "        phase: after_create\n"
            "        run: [make, bootstrap-offline]\n"
            "      - name: lint-report\n"
            "        phase: after_run\n"
            "        run: [uv, run, --offline, ruff, check, --exit-zero, .]\n"
            "        fatal: true\n"
        ),
    )
    [a, b] = load_config(d).repo("app").hooks
    assert (a.name, a.phase, a.run, a.is_fatal) == (
        "bootstrap",
        "after_create",
        ["make", "bootstrap-offline"],
        True,
    )
    assert (b.phase, b.is_fatal) == ("after_run", True)


def test_a_shell_string_hook_fails_to_load(tmp_path):  # (6)
    d = _dir(
        tmp_path,
        repos="repos:\n  - {alias: app, path: /srv/app, hooks: "
        "[{name: b, phase: after_create, run: 'make x'}]}\n",
    )
    with pytest.raises(ValidationError):
        load_config(d)


# --- event hooks -------------------------------------------------------------


def event(**kw) -> dict:
    return {"name": "slack", "on": ["stalled"], "command": "/usr/local/bin/n"} | kw


@pytest.mark.parametrize(
    "kw",
    [
        {"command": "hooks/notify"},
        {"command": "~/notify"},
        {"command": "./notify"},
        {"on": []},
        {"on": ["merged"]},
        {"on": "stalled"},
        {"timeout_seconds": 0},
        {"timeout_seconds": 121},
        {"name": "Slack"},
    ],
)
def test_event_hook_refusals(kw):  # (9)
    with pytest.raises(ValidationError):
        EventHook(**event(**kw))


@pytest.mark.parametrize(
    "on",
    [["delivered"], ["cancelled"], ["failed"], ["stalled", "failed"]],
)
def test_terminal_event_hooks_cannot_be_fatal(on):  # (9)
    assert FATAL_TEXT == EVENT_HOOK_NOT_FATAL
    with pytest.raises(ValidationError, match=re.escape(FATAL_TEXT)):
        EventHook(**event(on=on, fatal=True))
    assert EventHook(**event(on=on)).fatal is False  # reporting is fine


@pytest.mark.parametrize(
    "on", [["stalled"], ["cap_reached"], ["question"], list(FATAL_EVENTS)]
)
def test_stoppable_event_hooks_may_be_fatal(on):  # (9)
    h = EventHook(**event(on=on, fatal=True))
    assert h.fatal is True and h.on == on
    assert h.timeout_seconds == 30
    assert h.command == Path("/usr/local/bin/n")


def test_the_specs_event_yaml_loads_unquoted(tmp_path):  # (10)
    d = _dir(
        tmp_path,
        "hooks:\n"
        "  events:\n"
        "    - name: slack\n"
        "      on: [stalled, cap_reached, delivered, failed]\n"
        "      command: /usr/local/libexec/switchboard-hooks/slack-notify\n"
        "      timeout_seconds: 30\n"
        "    - name: pager\n"
        "      'on': [stalled]\n"
        "      command: /usr/local/libexec/switchboard-hooks/pager\n"
        "      fatal: true\n",
    )
    [slack, pager] = load_config(d).settings.hooks.events
    assert slack.on == ["stalled", "cap_reached", "delivered", "failed"]
    assert slack.command == Path("/usr/local/libexec/switchboard-hooks/slack-notify")
    assert (pager.on, pager.fatal) == (["stalled"], True)


def test_event_hooks_at_most_20_and_names_unique():  # (11)
    twenty = [event(name=f"h{i}") for i in range(20)]
    assert len(HooksSettings(events=twenty).events) == 20
    with pytest.raises(ValidationError):
        HooksSettings(events=[*twenty, event(name="h20")])
    with pytest.raises(ValidationError, match="unique"):
        HooksSettings(events=[event(), event(on=["failed"])])


# --- strictness and compatibility ---------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        "heartbeat:\n  silent_minute: 30\n",
        "budget:\n  max_task_token: 5\n",
        "hooks:\n  event: []\n",
        "hooks:\n  events:\n    - {name: s, on: [stalled], command: /x, retries: 2}\n",
    ],
)
def test_unknown_keys_under_m4r_settings_fail(tmp_path, extra):  # (12)
    with pytest.raises(ValidationError, match="Extra inputs"):
        load_config(_dir(tmp_path, extra))


def test_unknown_key_in_a_hook_entry_fails_but_top_level_repo_keys_are_ignored(
    tmp_path,
):  # (12)
    with pytest.raises(ValidationError, match="Extra inputs"):
        WorkspaceHook(**hook(shell=True))
    d = _dir(
        tmp_path,
        repos="repos:\n  - {alias: app, path: /srv/app, future_key: 1, hooks: []}\n",
    )
    assert load_config(d).repo("app").hooks == []


def test_configs_without_m4r_keys_load_with_defaults(tmp_path):  # (13)
    config = load_config(_dir(tmp_path, repos="repos:\n  - {alias: a, path: /a}\n"))
    s = config.settings
    assert s.heartbeat == HeartbeatSettings()
    assert s.budget == BudgetSettings()
    assert s.hooks == HooksSettings() and s.hooks.events == []
    assert config.repo("a").hooks == []
    example = load_config(EXAMPLE)
    assert example.settings.hooks.events == []
    assert all(r.hooks == [] for r in example.repos)
    one, two = settings(), settings()
    assert one.hooks.events is not two.hooks.events


def test_constants_match_the_models():  # (14)
    phase = typing.get_args(WorkspaceHook.model_fields["phase"].annotation)
    assert phase == HOOK_PHASES
    assert tuple(DEFAULT_FATAL) == HOOK_PHASES
    (on_item,) = typing.get_args(EventHook.model_fields["on"].annotation)
    assert typing.get_args(on_item) == HOOK_EVENTS
    assert HOOK_EVENTS == (
        "stalled", "cap_reached", "question", "delivered", "cancelled", "failed"
    )  # fmt: skip
    assert FATAL_EVENTS == ("stalled", "cap_reached", "question")
    assert set(FATAL_EVENTS) <= set(HOOK_EVENTS)
