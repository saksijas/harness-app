"""Codex commands keep the run's git pin (M3b Task 6 review, ruling 1).

Verified against codex-cli 0.159.3 (`thread/shellCommand` and `codex sandbox`
probes, no model turn): a command's env follows `shell_environment_policy`.
Its default keeps every inherited variable, but `ignore_default_excludes =
false` (in the operator's config.toml, or in a repo's own .codex/config.toml)
drops every name matching *KEY*: GIT_CONFIG_KEY_n go, GIT_CONFIG_COUNT stays,
and every git command fails ("missing config key GIT_CONFIG_KEY_0"), commits
included. `exclude` and `include_only` can drop the whole pin. `set` is
applied after the excludes, `include_only` after `set`; a thread `config`
table merges into the user's table, an array replaces it.

Failure modes: the pin missing from `set` (or only part of it); `set` sent
as a whole table that replaces the operator's own `set`/`exclude`; an
`include_only` that still drops the pin; an `include_only` sent when the
effective config has none (it would narrow every command's env); the pin
missing on resume; read-only runs not covered; a failed config/read losing
the `set` when the repo allows MCP servers.
"""

from dataclasses import replace

import pytest

from switchboard.core.worktrees import build_git_env, readonly_git_env
from switchboard.runtimes.codex import CodexSetupRefused
from switchboard.runtimes.repo_context import codex_config  # M4S Task 19
from switchboard.runtimes.tool_profiles import (  # M4S final fix A
    CODEX_FEATURES_OFF,
    CODEX_MEMORIES_OFF,
)
from tests.test_codex_capability import real_task
from tests.test_codex_runtime import make, settle

OK = {"turns": [[{"complete": {"status": "completed"}}]]}


def view(policy=None):
    config = {"shell_environment_policy": policy} if policy is not None else {}
    return {
        "config": config,
        "origins": {},
        "layers": [
            {
                "name": {"type": "user", "file": "/h/config.toml", "profile": None},
                "version": "v",
                "config": config,
                "disabledReason": None,
            }
        ],
    }


async def thread_config(tmp_path, script, *, resume=False, **over):
    git_dir, wt = real_task(tmp_path)
    session_id = "thr_old" if resume else None
    fake, rt, cb, spec = make(tmp_path, script, session_id=session_id)
    s = replace(spec, cwd=wt, git_dir=git_dir, **over)
    if resume:
        await rt.resume(s, "again")
    else:
        await rt.start(s, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [params] = fake.received("thread/resume" if resume else "thread/start")
    [env] = [r for r in fake.records() if "env_keys" in r]
    return params.get("config") or {}, env["git_env"], git_dir, wt


@pytest.mark.parametrize("capability", ["build", "read_only"])
@pytest.mark.parametrize("resume", [False, True])
async def test_every_pin_variable_is_set_for_the_threads_commands(
    tmp_path, capability, resume
) -> None:
    config, launched, git_dir, wt = await thread_config(
        tmp_path, OK, resume=resume, capability=capability
    )
    if capability == "build":
        expected = build_git_env(git_dir, wt)
    else:
        expected, pinned = readonly_git_env(git_dir, wt)
        assert pinned
    assert "GIT_CONFIG_KEY_0" in expected
    assert launched == expected  # the app-server's own git keeps it too
    policy = config["shell_environment_policy"]
    # Only `set`: a table merges into the operator's, nothing else is widened.
    assert policy == {"set": expected}


async def test_an_include_only_list_is_extended_by_the_pin_names(tmp_path) -> None:
    script = {**OK, "config_read": view({"include_only": ["PATH", "HOME*"]})}
    config, _launched, git_dir, wt = await thread_config(tmp_path, script)
    expected = build_git_env(git_dir, wt)
    policy = config["shell_environment_policy"]
    assert policy["set"] == expected
    assert policy["include_only"] == ["PATH", "HOME*", *sorted(expected)]


@pytest.mark.parametrize(
    "policy", [None, {}, {"include_only": []}, {"ignore_default_excludes": False}]
)
async def test_no_include_only_is_sent_when_none_is_in_effect(tmp_path, policy) -> None:
    script = {**OK, "config_read": view(policy)}
    config, *_ = await thread_config(tmp_path, script)
    assert set(config["shell_environment_policy"]) == {"set"}


# M4S Task 5 (deliberate change): a failed config/read used to start the
# thread with the pin in `set` when the repo allows MCP servers. Web search is
# now checked against that view for every run, so the run is refused instead
# (fail closed): no thread starts, with or without the pin.
async def test_a_failed_config_read_refuses_even_when_mcp_is_allowed(
    tmp_path,
) -> None:
    script = {**OK, "config_read_error": "boom"}
    with pytest.raises(CodexSetupRefused, match="web search"):
        await thread_config(tmp_path, script, allow_mcp=True)


async def test_no_pin_means_no_policy(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, OK)  # git_dir is not a repository
    await rt.start(replace(spec, allow_mcp=True), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    # M4S Task 5: the thread config holds only web search off. M4S Task 12
    # (deliberate change): and skills may not install MCP servers, on every
    # run (was: only while the repo's MCP servers are off). M4S Task 19
    # (deliberate change): and the checkout and its repository untrusted,
    # AGENTS.md and the repo's skills off, on every run.
    # M4S final fix A (deliberate change; features was the skill switch
    # only): connectors, plugins, browser and computer use, memories off.
    assert fake.received("thread/start")[0]["config"] == {
        "features": CODEX_FEATURES_OFF,
        "memories": CODEX_MEMORIES_OFF,
        "web_search": "disabled",
        **codex_config(spec.cwd, spec.git_dir),
    }
