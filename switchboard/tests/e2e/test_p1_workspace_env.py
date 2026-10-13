"""P1 Task 1 (roadmap 018 W1): the run identity env reaches workspace hooks,
validation commands and the agent's RunSpec.

Ways it can fail, written before the code:
1. a hook sees no SB_RUN_SLUG / COMPOSE_PROJECT_NAME / SB_DB_NAME (sudo's
   env_reset and the sandbox's --clearenv drop the daemon's env: the values
   must travel as argv);
2. a check sees the task's build worktree as SB_WORKTREE instead of the
   check checkout it runs in;
3. the agent's RunSpec carries no env, or a different slug than the hooks;
4. the existing SB_HOOK_PHASE / SB_TASK_ID / SB_REPO of a hook are lost
   behind the new prefix, or the operator's argv is changed;
5. the slug has characters a compose project or a database name rejects, or
   is longer than 48 characters, or the task id is cut when the alias is long;
6. the configured validation command in receipts carries the per-attempt
   checkout path (the identity must not enter the recorded argv).
"""

import pytest

from switchboard.core.workspace_env import slug_for
from tests.e2e.m4_harness import CHANGE, Agents, open_run, to_build
from tests.e2e.m4r_harness import M4RWorld

# The dump goes under .switchboard/ (ignored scratch): a file in the worktree
# root would make the freeze step see a dirty tree.
ARTIFACT = "p1_workspace_env"
DUMP = "env | grep -E '^(SB_|COMPOSE_)' | sort > .switchboard/sb-env"
HOOK = {"name": "dump", "phase": "after_create", "run": ["sh", "-c", DUMP]}
CHECK = {"name": "dump", "run": ["sh", "-c", DUMP]}
TID = "t_0123456789ab"


@pytest.mark.parametrize(
    ("alias", "expected"),
    [
        ("harness-app", "sb_harness_app_t_0123456789ab"),
        ("A..B--c", "sb_a_b_c_t_0123456789ab"),
    ],
)
def test_slug_for_table(alias, expected):
    assert slug_for(alias, TID) == expected


def test_slug_for_long_alias_is_cut_not_the_task_id():
    got = slug_for("x" * 60, TID)
    assert len(got) == 48 and got.endswith("_t_0123456789ab")
    assert set(got) <= set("abcdefghijklmnopqrstuvwxyz0123456789_")


def env_lines(text: str, tmp: str) -> list[str]:
    return text.replace(tmp, "<tmp>").splitlines()


def test_identity_reaches_hooks_checks_and_agent(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch, validation=[CHECK])
    w.edit_repo(hooks=[HOOK])
    w.start()
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        task_id = w.workflow()["task_id"]
        slug = "sb_app_" + task_id

        # 1. the after_create hook, in the build worktree
        hook_env = w.read_worktree(".switchboard/sb-env")
        assert f"SB_RUN_SLUG={slug}" in hook_env
        assert f"COMPOSE_PROJECT_NAME={slug}" in hook_env
        assert f"SB_DB_NAME={slug}" in hook_env
        assert f"SB_WORKTREE={w.worktree_of(task_id)}" in hook_env
        assert f"SB_REPO_ROOT={w.repo_path}" in hook_env
        assert "SB_PORT_BASE=20000" in hook_env  # P1 Task 2: the port lease
        # the M4R variables of a hook stay, next to the new ones
        assert "SB_HOOK_PHASE=after_create" in hook_env
        assert f"SB_TASK_ID={task_id}" in hook_env and "SB_REPO=app" in hook_env

        # 2. the agent's RunSpec
        spec, _ = w.fake("claude").started[-1]
        assert spec.env["SB_RUN_SLUG"] == slug
        assert spec.env["SB_WORKTREE"] == str(w.worktree_of(task_id))
        agent_env = dict(sorted(spec.env.items()))

        # 3. the validation command, in the check checkout
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        open_run(w, "review", seen)
        checks = w.rows(
            "SELECT path FROM workspaces WHERE task_id = ? AND kind = 'check'",
            task_id,
        )
        assert len(checks) == 1
        checkout = checks[0]["path"]
        check_env = (w.tmp / checkout / ".switchboard/sb-env").read_text()
        assert f"SB_RUN_SLUG={slug}" in check_env
        assert f"COMPOSE_PROJECT_NAME={slug}" in check_env
        assert f"SB_WORKTREE={checkout}" in check_env  # the checkout, not the build
        assert f"SB_WORKTREE={w.worktree_of(task_id)}\n" not in check_env
        # the receipt records the configured command, not the identity
        receipts = w.snapshot()["receipts"]
        assert [r[0] for r in receipts] == ["dump"]
        argv = w.rows("SELECT argv_json FROM validation_receipts")[0]["argv_json"]
        assert argv == '["sh", "-c", "' + DUMP + '"]'

        tmp = str(w.tmp.resolve())
        w.record(
            "1 the identity reaches hooks, checks and the agent",
            hook_env=env_lines(hook_env, tmp),
            check_env=env_lines(check_env, tmp),
            agent_env={k: v.replace(tmp, "<tmp>") for k, v in agent_env.items()},
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
