"""A repo's `.claude/settings.json` `env` block cannot undo the git pin (M3b
final security review S1b, defence in depth behind the runtime lock).

The Claude CLI applies a settings `env` block to its own process and to its
Bash commands, on top of the SDK's `options.env`: `GIT_DIR`,
`GIT_CONFIG_COUNT`/`KEY`/`VALUE`, a pager, an editor, a shell startup file or
a library preload there would win over the pin (runtimes/claude.py) and run a
program outside the sandbox. setting_sources=["project"] loads that file.

Failure modes pinned here:
1. The env names are not reported (repo setup report, doctor, the CLI line).
2. A Claude session opens although the env sets a GIT_* name, a pager,
   editor or shell-ish name, a loader preload or PATH (either capability).
3. The check is fooled by what the report caps: an unsafe name sorted past
   MAX_NAMES, or longer than MAX_NAME, slips through.
4. A settings file Switchboard cannot read (oversized, a symlink out of the
   repo, invalid JSON, an `env` that is not an object) is treated as "no
   env": the CLI may still load it, so the session must be refused.
5. A benign env (or none) is refused: Claude runs stop working.
6. Doctor's `repo setup <alias>` passes for an unsafe env.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from switchboard.config import RepoConfig
from switchboard.core.agent_setup import (
    MAX_FILE,
    MAX_NAME,
    MAX_NAMES,
    claude_env_problem,
    describe_setup,
    detect_setup,
)
from switchboard.core.worktrees import WorktreeError
from switchboard.doctor import _repo_setups
from switchboard.runtimes.claude import ClaudeRuntime
from tests.test_claude_runtime import FakeClient, Recorder, spec
from tests.test_doctor_personas import cfg

UNSAFE = [
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0",
    "GIT_CONFIG_VALUE_0",
    "GIT_CONFIG_PARAMETERS",
    "GIT_CONFIG_GLOBAL",
    "GIT_SSH_COMMAND",
    "GIT_EXTERNAL_DIFF",
    "git_dir",  # case: refused too (fail closed)
    "PAGER",
    "GIT_PAGER",
    "EDITOR",
    "VISUAL",
    "SHELL",
    "BASH_ENV",
    "ENV",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "PATH",
    # Beyond the ruling's list, same reason: git reads $HOME/.gitconfig and
    # $XDG_CONFIG_HOME/git/config (filters, aliases), bash imports BASH_FUNC_*
    # functions (a `git` function), node children read NODE_OPTIONS, shells
    # run PROMPT_COMMAND and read $ZDOTDIR.
    "HOME",
    "XDG_CONFIG_HOME",
    "BASH_FUNC_git%%",
    "NODE_OPTIONS",
    "PROMPT_COMMAND",
    "ZDOTDIR",
    # Pair Task 7 fix round 4: the CLI's shell pick and command wrapper
    "CLAUDE_CODE_SHELL",
    "CLAUDE_CODE_SHELL_PREFIX",
    "claude_code_shell",
]


def settings(root: Path, data: object | str) -> Path:
    (root / ".claude").mkdir(parents=True, exist_ok=True)
    path = root / ".claude" / "settings.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    return path


@pytest.mark.parametrize("name", UNSAFE)
def test_an_unsafe_env_name_is_a_problem(tmp_path, name) -> None:
    settings(tmp_path, {"env": {"FOO": "1", name: "x"}})
    problem = claude_env_problem(tmp_path)
    assert problem is not None and name in problem
    assert ".claude/settings.json" in problem
    setup = detect_setup(tmp_path)
    assert name in setup.claude_env and name in setup.claude_env_unsafe
    assert "FOO" not in setup.claude_env_unsafe


def test_benign_or_no_env_is_fine(tmp_path) -> None:
    assert claude_env_problem(tmp_path) is None  # no .claude at all
    settings(tmp_path, {"permissions": {"allow": []}})
    assert claude_env_problem(tmp_path) is None
    benign = {"FOO": "1", "CLAUDE_CODE_MAX_OUTPUT_TOKENS": "9", "LDFLAGS": "-x"}
    settings(tmp_path, {"env": benign})
    assert claude_env_problem(tmp_path) is None
    setup = detect_setup(tmp_path)
    assert setup.claude_env == tuple(sorted(benign))
    assert setup.claude_env_unsafe == ()


def test_the_report_caps_names_but_the_check_does_not(tmp_path) -> None:
    many = {f"A{i:04d}": "1" for i in range(MAX_NAMES + 20)}
    settings(tmp_path, {"env": {**many, "ZZ_OK": "1", "PATH": "/evil"}})
    setup = detect_setup(tmp_path)
    assert len(setup.claude_env) == MAX_NAMES and "PATH" not in setup.claude_env
    assert setup.claude_env_unsafe == ("PATH",)  # past the cap, still found
    assert "PATH" in (claude_env_problem(tmp_path) or "")
    long = "GIT_" + "X" * (MAX_NAME + 10)
    settings(tmp_path, {"env": {long: "1"}})
    assert claude_env_problem(tmp_path) is not None
    [shown] = detect_setup(tmp_path).claude_env_unsafe
    assert len(shown) <= MAX_NAME + 3 and shown.startswith("GIT_X")


@pytest.mark.parametrize(
    "case", ["oversized", "symlink out", "invalid json", "env not an object"]
)
def test_an_unreadable_settings_file_fails_closed(tmp_path, case) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    if case == "oversized":
        pad = "x" * (MAX_FILE + 10)
        settings(root, json.dumps({"pad": pad, "env": {"GIT_DIR": "/evil"}}))
    elif case == "symlink out":
        outside = tmp_path / "outside.json"
        outside.write_text(json.dumps({"env": {"GIT_DIR": "/evil"}}))
        (root / ".claude").mkdir()
        (root / ".claude" / "settings.json").symlink_to(outside)
    elif case == "invalid json":
        settings(root, '{"env": {"GIT_DIR": "/evil"},}')
    else:
        settings(root, {"env": ["GIT_DIR=/evil"]})
    problem = claude_env_problem(root)
    assert problem is not None and ".claude/settings.json" in problem


def test_describe_setup_names_the_env_and_the_refusal(tmp_path) -> None:
    settings(tmp_path, {"env": {"FOO": "1", "GIT_DIR": "/evil"}})
    line = describe_setup(
        RepoConfig(alias="app", path=tmp_path), detect_setup(tmp_path)
    )
    assert "env [FOO, GIT_DIR]" in line
    assert "Claude runs refused" in line and "GIT_DIR" in line


async def open_claude(cwd: Path, capability: str):
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    await rt.start(replace(spec(cwd), capability=capability), "go")
    return rt


@pytest.mark.parametrize("capability", ["build", "read_only"])
async def test_a_claude_session_is_refused_for_an_unsafe_env(
    tmp_path, capability
) -> None:
    settings(tmp_path, {"env": {"GIT_CONFIG_COUNT": "1"}})
    with pytest.raises(WorktreeError, match="GIT_CONFIG_COUNT") as caught:
        await open_claude(tmp_path, capability)
    assert "refused" in str(caught.value) and "env" in str(caught.value)
    assert FakeClient.instances == []  # no CLI was started


async def test_a_claude_session_opens_with_a_benign_env(tmp_path) -> None:
    settings(tmp_path, {"env": {"FOO": "1"}})
    rt = await open_claude(tmp_path, "build")
    assert len(FakeClient.instances) == 1
    await rt.close("r_1")


async def test_a_resumed_session_is_checked_again(tmp_path) -> None:
    rt = await open_claude(tmp_path, "build")
    await rt.close("r_1")
    settings(tmp_path, {"env": {"BASH_ENV": "/x"}})
    with pytest.raises(WorktreeError, match="BASH_ENV"):
        await rt.resume(spec(tmp_path, session_id="s1"), "again")


def test_doctor_fails_repo_setup_for_an_unsafe_env(tmp_path) -> None:
    config = cfg(tmp_path)
    settings(config.repos[0].path, {"env": {"EDITOR": "vim", "FOO": "1"}})
    [check] = _repo_setups(config)
    assert not check.ok
    assert "EDITOR" in check.detail and "fix:" in check.detail
    settings(config.repos[0].path, {"env": {"FOO": "1"}})
    [check] = _repo_setups(config)
    assert check.ok and "env [FOO]" in check.detail
