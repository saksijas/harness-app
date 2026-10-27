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

031 Task 14: 3 and 5 stay; 1, 2, 4 and 6 went with Deliver's build hooks and
checks (workspace hooks run for no task: gap G3).
"""

import pytest

from switchboard.core.workspace_env import slug_for
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "p1_workspace_env"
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


def test_identity_reaches_the_agent(tmp_path, monkeypatch):
    """031 Task 14: the agent's RunSpec of the Builder's manual run (a
    delivery's build before). The hooks' and the checks' halves went with
    Deliver: workspace hooks run for no task (gap G3) and Core runs no check
    for a composed task."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api(
            "POST",
            "/api/tasks",
            json={"title": "Queue answers 409", "repo": "app", "mode": "code",
                  "start": True},
        )  # fmt: skip
        assert r.status_code == 201, r.text
        task_id = r.json()["id"]
        slug = "sb_app_" + task_id
        spec, _ = w.fake("claude").started[-1]
        assert spec.env["SB_RUN_SLUG"] == slug
        assert spec.env["COMPOSE_PROJECT_NAME"] == slug
        assert spec.env["SB_DB_NAME"] == slug
        assert spec.env["SB_WORKTREE"] == str(w.worktree_of(task_id))
        assert spec.env["SB_REPO_ROOT"] == str(w.repo_path)
        assert spec.env["SB_PORT_BASE"] == "20000"  # P1 Task 2: the port lease
        tmp = str(w.tmp.resolve())
        agent_env = dict(sorted(spec.env.items()))
        w.record(
            "1 the identity reaches the agent",
            agent_env={k: v.replace(tmp, "<tmp>") for k, v in agent_env.items()},
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
