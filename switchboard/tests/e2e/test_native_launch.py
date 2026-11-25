"""091 Task 1: a native task launches in the native lane (spec 2026-11-25-091
§4, §5.1, §6). One artifact, `native_launch`.

Failure modes, written before the code (AGENTS.md):
1. a native task's run gets the persona's tool list, strict MCP, no setting
   sources, Core's REPO_DATA note or the fenced repo-instructions block;
2. it runs asking for permission, without full access, or with the daemon's
   gh instead of the operator's own;
3. its first prompt is not the brief (the goal first);
4. a repo left composed gets any of the native lane (setting sources,
   non-strict MCP);
5. a native task is admitted on Codex;
6. the brief's lines appear when they do not apply, or in another order;
7. a task admitted with its Linear issue works on `sb/<task id>` instead of
   the issue's branch.
"""

from pathlib import Path

import pytest

from switchboard.core.agent_setup import REPO_DATA
from switchboard.native.lane import NATIVE_LANE_INSTRUCTIONS, brief
from tests.e2e.m4_harness import git
from tests.e2e.native_harness import NativeWorld


@pytest.fixture
def native_world(tmp_path, monkeypatch):
    w = NativeWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


def test_native_task_launches_in_the_native_lane(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Add a retry to the fee sync")
    spec = w.spec(task)
    assert spec.native_lane and spec.full_access and spec.skip_permissions
    assert spec.no_ask is False and spec.gh is None
    assert spec.instructions == NATIVE_LANE_INSTRUCTIONS
    assert spec.tools == () and spec.plugins == ()
    a = w.argv(task)
    assert a["setting_sources"] == ["user", "project", "local"]
    assert a["strict_mcp_config"] is False
    assert a["permission_mode"] == "bypassPermissions"
    assert "tools" not in a and "disallowed_tools" not in a
    assert "REPO_DATA" not in a["system_prompt"]["append"]
    assert REPO_DATA not in a["system_prompt"]["append"]
    assert a["system_prompt"]["append"] == NATIVE_LANE_INSTRUCTIONS
    assert w.prompt(task).startswith("Add a retry to the fee sync")
    assert "repo_instructions_untrusted" not in w.prompt(task)
    w.artifact("native_launch")


def test_composed_repo_launch_is_unchanged(native_world):
    w = native_world  # "app" left composed
    spec = w.composed_build_spec()
    assert spec.native_lane is False
    assert w.argv_of(spec)["setting_sources"] == []
    assert w.argv_of(spec)["strict_mcp_config"] is True
    assert "tools" in w.argv_of(spec)


def test_linear_task_works_on_the_issue_branch(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee sync retry", linear_id="1ALL-7", reviewers=("ana",))
    run = w.run(task)
    assert run.branch == "1all-7-fee-sync-retry"
    assert git("branch", "--show-current", cwd=Path(run.worktree)) == run.branch
    assert w.prompt(task) == "Fee sync retry\n\nLinear: 1ALL-7\nReviewers: ana"


def test_native_task_refuses_codex(native_world):
    w = native_world
    w.native_repo()
    assert "native tasks run on Claude only" in w.admit_error("x", runtime="codex")


def test_brief_lines():
    full = brief(
        "G", issue=("1ALL-1", "https://l/1"), reviewers=("a", "b"), direct=True
    )
    assert full == (
        "G\n\nLinear: 1ALL-1 https://l/1\nReviewers: a, b\n"
        "Mode: direct. Skip the plan PR and build."
    )
    assert brief("G", issue=None, reviewers=(), direct=False) == "G"
