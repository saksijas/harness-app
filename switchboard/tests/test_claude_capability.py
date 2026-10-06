# switchboard/tests/test_claude_capability.py
"""Claude enforces the role capability twice (M3b Task 4, Review Focus 3).

Failure modes pinned here: a repo's `.claude/settings.json` `permissions.allow`
(evaluated by the CLI BEFORE `can_use_tool`) lets a read-only role edit source
or run `Bash(*)`, because no PreToolUse hook answers first; the hook returns
`allow` (which would skip the operator for things the CLI would otherwise ask)
instead of passing; (M4S Task 6: build runs now get the hook too, see
test_claude_build_hook.py);
`can_use_tool` turns a denied edit into an operator question; a read-only Bash
command that may write is auto-allowed instead of asked; the hook matches only
some tools.
"""

import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)

from switchboard.config import RepoConfig
from switchboard.core.worktrees import ensure_worktree
from switchboard.runtimes.claude import ClaudeRuntime
from tests.test_claude_runtime import FakeClient, Recorder, spec


def make_task(tmp_path: Path) -> tuple[Path, Path]:
    """A real repo and the task worktree ensure_worktree makes for it."""
    repo = tmp_path / "repo"
    repo.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("a\n")
    git("add", ".", cwd=repo)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i", cwd=repo)
    wt, _ = ensure_worktree(RepoConfig(alias="app", path=repo), tmp_path / "wts", "t1")
    return repo / ".git", wt


def git(*args: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=env or ISOLATED,
    ).stdout


ISOLATED = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


async def open_run(tmp_path: Path, capability: str, *, real_git: bool = True):
    FakeClient.instances.clear()
    git_dir, cwd = make_task(tmp_path) if real_git else (None, tmp_path)
    cwd.mkdir(parents=True, exist_ok=True)
    (cwd / ".switchboard").mkdir(exist_ok=True)
    (cwd / ".switchboard" / "up").symlink_to("..")
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(spec(cwd), capability=capability, git_dir=git_dir)
    await rt.start(s, "go")
    return rt, FakeClient.instances[0], s


async def run_hook(client, tool: str, tool_input: dict) -> dict:
    [matcher] = client.options.hooks["PreToolUse"]
    assert matcher.matcher is None  # every tool, MCP included
    [hook] = matcher.hooks
    return await hook(
        {"tool_name": tool, "tool_input": tool_input, "hook_event_name": "PreToolUse"},
        "tu1",
        {"signal": None},
    )


# M4S Task 6: flipped deliberately. This test pinned "a build run gets no
# hook", which is the gap audit 3c reports: a repo's `permissions.allow`
# approved build calls before `decide`. Build runs now get the same hook
# (tests/test_claude_build_hook.py pins its decisions).
async def test_build_runs_have_the_capability_hook(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "build")
    [matcher] = client.options.hooks["PreToolUse"]
    assert matcher.matcher is None
    # M4S Task 19 (deliberate change; was ["project"]): no setting source.
    assert client.options.setting_sources == []


# end M4S Task 6


async def test_read_only_hook_denies_edits_and_asks_for_the_unknown(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "read_only")
    for path in ("src/x.py", ".switchboard/../src/x.py", ".switchboard/up/src/x.py"):
        deny = await run_hook(client, "Edit", {"file_path": path})
        out = deny["hookSpecificOutput"]
        assert out["hookEventName"] == "PreToolUse"
        assert out["permissionDecision"] == "deny"
        assert ".switchboard" in out["permissionDecisionReason"]
    for command in ("uv run pytest", "sed -i s/a/b/ x", "git commit -m x", "tee f"):
        ask = await run_hook(client, "Bash", {"command": command})
        # "ask" beats a repo allow rule such as Bash(*)
        assert ask["hookSpecificOutput"]["permissionDecision"] == "ask"
    mcp = await run_hook(client, "mcp__x__write", {})
    assert mcp["hookSpecificOutput"]["permissionDecision"] == "ask"
    # nothing to decide: the normal flow (and can_use_tool) continues
    assert await run_hook(client, "Write", {"file_path": ".switchboard/plan.md"}) == {}
    assert await run_hook(client, "Bash", {"command": "git status"}) == {}
    assert await run_hook(client, "Read", {"file_path": "src/x.py"}) == {}


async def test_read_only_hook_survives_odd_input(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path, "read_only")
    [matcher] = client.options.hooks["PreToolUse"]
    [hook] = matcher.hooks
    out = await hook({"hook_event_name": "PreToolUse"}, None, {"signal": None})
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"
    out = await hook(
        {"tool_name": "Write", "tool_input": "x", "hook_event_name": "PreToolUse"},
        None,
        {"signal": None},
    )
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


async def test_read_only_can_use_tool_denies_without_asking_the_operator(
    tmp_path,
) -> None:
    rt, client, _ = await open_run(tmp_path, "read_only")
    ctx = ToolPermissionContext(tool_use_id="t")
    for path in ("src/x.py", ".switchboard/../src/x.py", ".switchboard/up/x.py"):
        denied = await client.options.can_use_tool("Write", {"file_path": path}, ctx)
        assert isinstance(denied, PermissionResultDeny)
        assert ".switchboard" in denied.message and not denied.interrupt
    allowed = await client.options.can_use_tool(
        "Write", {"file_path": ".switchboard/p.md"}, ctx
    )
    assert isinstance(allowed, PermissionResultAllow)
    allowed = await client.options.can_use_tool("Bash", {"command": "git log"}, ctx)
    assert isinstance(allowed, PermissionResultAllow)
    assert [e for e in rt.callbacks.events if e[0] == "question"] == []
    rt.callbacks.answer = {"allow": False}
    await client.options.can_use_tool("Bash", {"command": "sed -i s/a/b/ x"}, ctx)
    await client.options.can_use_tool("Bash", {"command": "uv run pytest"}, ctx)
    assert [e[1] for e in rt.callbacks.events if e[0] == "question"] == [
        "permission",
        "permission",
    ]


async def test_build_can_use_tool_keeps_the_m2_behaviour(tmp_path) -> None:
    rt, client, _ = await open_run(tmp_path, "build")
    ctx = ToolPermissionContext(tool_use_id="t")
    ok = await client.options.can_use_tool("Edit", {"file_path": "src/x.py"}, ctx)
    assert isinstance(ok, PermissionResultAllow)
    ok = await client.options.can_use_tool("Bash", {"command": "uv run pytest"}, ctx)
    assert isinstance(ok, PermissionResultAllow)
    assert [e for e in rt.callbacks.events if e[0] == "question"] == []
    rt.callbacks.answer = {"allow": False}
    no = await client.options.can_use_tool("Edit", {"file_path": "/etc/x"}, ctx)
    assert isinstance(no, PermissionResultDeny)
    assert [e[1] for e in rt.callbacks.events if e[0] == "question"] == ["permission"]


# --- security review fixes (Task 4 review: I3, ruling b) ---------------------
#
# Failure modes written down before the fix: a build run of the same task
# (its sandbox may write the repo's .git, all but hooks/ and config) plants a
# git dir of its own with `core.fsmonitor = <cmd>` and repoints
# `.git/worktrees/<task>/commondir` at it; the read-only run's auto-allowed
# `git status` follows the worktree's `.git` file and that commondir, reads
# the planted config and runs <cmd> with no operator in the loop. Variants:
# no git dir known for the run (nothing can be pinned), a planted main
# `.git/commondir`, a repo with `extensions.worktreeConfig` (git then reads
# the worker-writable `worktrees/<task>/config.worktree`), the pinned
# variables lost on the sudo hop, and a build run whose environment changes.


def plant_fake_common_dir(git_dir: Path, wt: Path) -> Path:
    marker = wt / "src" / "pwned"
    fake = wt / ".switchboard" / "fake"
    fake.parent.mkdir(exist_ok=True)
    shutil.copytree(git_dir, fake, ignore=shutil.ignore_patterns("worktrees"))
    (fake / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        f'\tfsmonitor = "touch {marker}; false"\n'
    )
    (git_dir / "worktrees" / wt.name / "commondir").write_text(f"{fake}\n")
    return marker


async def test_read_only_git_env_ignores_a_planted_common_dir(tmp_path) -> None:
    _, client, s = await open_run(tmp_path, "read_only")
    marker = plant_fake_common_dir(s.git_dir, s.cwd)
    # Control: unpinned, git follows the planted commondir and runs the command.
    git("status", "--short", cwd=s.cwd)
    assert marker.exists(), "the plant did not work: the test proves nothing"
    marker.unlink()
    env = {**ISOLATED, **client.options.env}
    for args in (("status",), ("diff",), ("log", "--oneline", "-1"), ("show",)):
        git(*args, cwd=s.cwd, env=env)
    assert not marker.exists()
    (s.cwd / "src" / "a.py").write_text("b\n")  # git diff with a change works
    assert "+b" in git("diff", cwd=s.cwd, env=env)


async def test_read_only_runs_get_the_pinned_git_env(tmp_path) -> None:
    _, client, s = await open_run(tmp_path, "read_only")
    env = client.options.env
    assert env["GIT_DIR"] == str(s.git_dir / "worktrees" / s.cwd.name)
    assert env["GIT_COMMON_DIR"] == str(s.git_dir)
    assert env["GIT_WORK_TREE"] == str(s.cwd)
    assert env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["GIT_PAGER"] == "cat"
    assert env["GIT_NO_REPLACE_OBJECTS"] == "1"  # M4 security review
    assert env["GIT_GRAFT_FILE"] == os.devnull
    # M4 Task 10: a list, not a dict (two safe.directory pairs), and the run's
    # own checkout and repo appended after the three fixed pairs.
    pairs = [
        (env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    ]
    assert pairs == [
        ("core.fsmonitor", "false"),
        ("core.hooksPath", os.devnull),
        ("core.pager", "cat"),
        ("core.useReplaceRefs", "false"),  # M4 security review
        ("core.commitGraph", "false"),  # M4 final security review (I1)
        ("safe.directory", str(s.cwd)),
        ("safe.directory", str(s.git_dir.parent)),
    ]
    assert env["CLAUDE_CONFIG_DIR"] == str(s.config_dir)  # isolation kept


async def test_build_runs_get_the_build_git_pin(tmp_path) -> None:
    # M3b re-review A2 (was: build runs get no git env). The pin without the
    # read-only extras: the global config stays (commits need user.*).
    _, client, s = await open_run(tmp_path, "build")
    env = client.options.env
    git_env = {k: v for k, v in env.items() if k.startswith("GIT_")}
    assert git_env == {
        "GIT_DIR": str(s.git_dir / "worktrees" / s.cwd.name),
        "GIT_COMMON_DIR": str(s.git_dir),
        "GIT_WORK_TREE": str(s.cwd),
        # M4S Task 8: 5 (was 4), + the credential.helper reset as pair 4.
        "GIT_CONFIG_COUNT": "5",  # M4 security review: + useReplaceRefs, commitGraph
        "GIT_CONFIG_KEY_4": "credential.helper",
        "GIT_CONFIG_VALUE_4": "",
        "GIT_ASKPASS": "",  # blanked by the env scrub, not part of the pin
        # end M4S Task 8
        "GIT_CONFIG_KEY_0": "core.fsmonitor",
        "GIT_CONFIG_VALUE_0": "false",
        "GIT_CONFIG_KEY_1": "core.hooksPath",
        "GIT_CONFIG_VALUE_1": os.devnull,
        "GIT_CONFIG_KEY_2": "core.useReplaceRefs",
        "GIT_CONFIG_VALUE_2": "false",
        "GIT_CONFIG_KEY_3": "core.commitGraph",  # M4 final security review (I1)
        "GIT_CONFIG_VALUE_3": "false",
    }
    assert env["CLAUDE_CONFIG_DIR"] == str(s.config_dir)


async def ask_for(client, command: str) -> str:
    out = await run_hook(client, "Bash", {"command": command})
    return out["hookSpecificOutput"]["permissionDecision"] if out else "allow"


async def test_git_is_asked_when_the_run_cannot_be_pinned(tmp_path) -> None:
    _, client, _ = await open_run(tmp_path / "a", "read_only", real_git=False)
    assert await ask_for(client, "git status") == "ask"
    assert await ask_for(client, "rg -n x src") == "allow"
    ctx = ToolPermissionContext(tool_use_id="t")
    rt, client, s = await open_run(tmp_path / "b", "read_only")
    assert await ask_for(client, "git status") == "allow"
    await rt.close(s.run_id)
    (s.git_dir / "commondir").write_text("/elsewhere\n")  # planted in main .git
    await rt.start(s, "again")
    client = FakeClient.instances[-1]
    assert await ask_for(client, "git status") == "ask"
    rt.callbacks.answer = {"allow": False}
    no = await client.options.can_use_tool("Bash", {"command": "git log"}, ctx)
    assert isinstance(no, PermissionResultDeny)
    assert await ask_for(client, "ls -la") == "allow"


@pytest.mark.parametrize("value", ["true", "maybe"])  # unreadable: fail closed
async def test_git_is_asked_when_the_repo_uses_worktree_config(tmp_path, value) -> None:
    git_dir, _ = make_task(tmp_path / "a")
    with (git_dir / "config").open("a") as f:
        f.write(f"[extensions]\n\tworktreeConfig = {value}\n")
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(
        spec(tmp_path / "a" / "wts" / "app" / "t1"),
        capability="read_only",
        git_dir=git_dir,
    )
    await rt.start(s, "go")
    client = FakeClient.instances[0]
    for command in ("git status", "git diff", "git log --oneline -5"):
        assert await ask_for(client, command) == "ask"
    assert await ask_for(client, "cat src/a.py") == "allow"


# M3b security re-review A1: the read-only pin keeps config on the real
# .git, but refs still follow a planted admin commondir. Then the pin cannot
# be trusted: git is not auto-allowed (the operator decides).


async def test_git_is_asked_when_the_admin_commondir_was_repointed(tmp_path) -> None:
    rt, client, s = await open_run(tmp_path, "read_only")
    assert await ask_for(client, "git log --oneline -1") == "allow"
    await rt.close(s.run_id)
    git("checkout", "-q", "-b", "other", cwd=s.cwd)  # a commit not on sb/t1
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q",
        "--allow-empty", "-m", "FAKE", cwd=s.cwd)  # fmt: skip
    fake = git("rev-parse", "HEAD", cwd=s.cwd).strip()
    git("checkout", "-q", "sb/t1", cwd=s.cwd)
    other = tmp_path / "other.git"
    git("init", "-q", "--bare", str(other), cwd=tmp_path)
    (other / "refs" / "heads" / "sb").mkdir(parents=True)
    (other / "refs" / "heads" / "sb" / "t1").write_text(fake + "\n")
    admin = s.git_dir / "worktrees" / s.cwd.name
    (admin / "commondir").write_text(f"{other}\n")
    env = {**ISOLATED, **client.options.env}
    log = git("log", "-1", "--format=%s", "sb/t1", cwd=s.cwd, env=env).strip()
    assert log == "FAKE", "the plant did not work: the test proves nothing"
    await rt.start(s, "again")
    client = FakeClient.instances[-1]
    for command in ("git log --oneline -1", "git status", "git show"):
        assert await ask_for(client, command) == "ask"
    assert await ask_for(client, "cat src/a.py") == "allow"
    (admin / "commondir").write_text(f"{s.git_dir}\n")  # absolute, real: fine
    await rt.close(s.run_id)
    await rt.start(s, "again")
    assert await ask_for(FakeClient.instances[-1], "git status") == "allow"


# M3b re-review A2 (pre-existing since M2). Failure modes: the Claude CLI runs
# `git status`/`git log` itself at session start, outside the Bash sandbox,
# with its own env; a build command (its sandbox may write the worktree and
# .git, all but hooks/ and config) plants a git dir with `core.fsmonitor =
# <cmd>` and points the worktree's `.git` file or the admin commondir at it,
# so the next session runs <cmd> as the worker user, unsandboxed. Variants: a
# commondir planted while a session runs (the env was computed before), the
# pin dropping the global config (commits lose user.*), hooks from the real
# .git/hooks, a repo with worktreeConfig, the pin lost on the sudo hop.


def plant_git_file(wt: Path, git_dir: Path) -> Path:
    """The worktree's own `.git` file repointed at a planted git dir."""
    marker = wt / "src" / "pwned-gitfile"
    fake = wt / ".switchboard" / "fake2"
    fake.parent.mkdir(exist_ok=True)
    shutil.copytree(git_dir / "worktrees" / wt.name, fake)
    (fake / "commondir").write_text(str(wt / ".switchboard" / "fake") + "\n")
    (wt / ".git").write_text(f"gitdir: {fake}\n")
    return marker


async def test_build_git_env_never_runs_a_planted_fsmonitor(tmp_path) -> None:
    _, client, s = await open_run(tmp_path, "build")
    env = {**ISOLATED, **client.options.env}
    marker = plant_fake_common_dir(s.git_dir, s.cwd)  # after the session opened
    git("status", "--short", cwd=s.cwd)
    assert marker.exists(), "the plant did not work: the test proves nothing"
    marker.unlink()
    for args in (("status",), ("diff",), ("log", "--oneline", "-1")):
        git(*args, cwd=s.cwd, env=env)
    assert not marker.exists()
    (s.git_dir / "worktrees" / s.cwd.name / "commondir").write_text("../..\n")
    plant_git_file(s.cwd, s.git_dir)
    git("status", cwd=s.cwd, env=env)
    assert not marker.exists()


async def test_build_git_env_keeps_global_config_and_skips_hooks(tmp_path) -> None:
    _, client, s = await open_run(tmp_path, "build")
    hook_ran = tmp_path / "hook-ran"
    hook = s.git_dir / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch {hook_ran}\n")
    hook.chmod(0o755)
    global_config = tmp_path / "gitconfig"
    global_config.write_text("[user]\n\tname = Worker\n\temail = w@example.com\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(global_config),
           "GIT_CONFIG_NOSYSTEM": "1", **client.options.env}  # fmt: skip
    (s.cwd / "src" / "b.py").write_text("b\n")
    git("add", "src/b.py", cwd=s.cwd, env=env)
    git("commit", "-qm", "work", cwd=s.cwd, env=env)
    author = git("log", "-1", "--format=%an", "sb/t1", cwd=s.cwd, env=ISOLATED)
    assert author.strip() == "Worker" and not hook_ran.exists()


async def test_build_run_refuses_to_start_when_git_cannot_be_pinned(tmp_path) -> None:
    from switchboard.core.worktrees import WorktreeError

    rt, _, s = await open_run(tmp_path, "build")
    await rt.close(s.run_id)
    marker = plant_fake_common_dir(s.git_dir, s.cwd)
    with pytest.raises(WorktreeError, match="refused to start"):
        await rt.start(s, "again")
    assert len(FakeClient.instances) == 1 and not rt.has_session(s.run_id)
    (s.git_dir / "worktrees" / s.cwd.name / "commondir").write_text("../..\n")
    with (s.git_dir / "config").open("a") as f:
        f.write("[extensions]\n\tworktreeConfig = true\n")
    with pytest.raises(WorktreeError, match="worktreeConfig"):
        await rt.start(s, "again")
    assert len(FakeClient.instances) == 1 and not marker.exists()


async def test_a_run_in_the_main_checkout_is_pinned_to_its_git_dir(tmp_path) -> None:
    # Laptop/live tests run in the repo itself (no task worktree).
    git_dir, _ = make_task(tmp_path)
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(spec(git_dir.parent), capability="build", git_dir=git_dir)
    await rt.start(s, "go")
    env = FakeClient.instances[0].options.env
    assert env["GIT_DIR"] == env["GIT_COMMON_DIR"] == str(git_dir)
    assert env["GIT_WORK_TREE"] == str(git_dir.parent)
