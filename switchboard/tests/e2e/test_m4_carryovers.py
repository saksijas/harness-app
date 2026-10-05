# switchboard/tests/e2e/test_m4_carryovers.py (stub; Task 20 replaces the body)
"""Carry-overs from M3 (spec §17 scenario 14; §19).

Failure modes: create_task(start=True) refused after creation not returning
the task id (the orchestrator creates it twice); /queue on a task locked to
another runtime accepted; a read-only review run's git env missing the
safe.directory entries; the runs_task index missing."""

import pytest

ARTIFACT_KEYS = (
    "m4_carryovers",
    (
        "create_task",
        "queue_locked",
        "safe_directory",
        "indexes",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)


@pytest.mark.xfail(strict=True, reason="M4 scenario stub: turned green by Task 20")
def test_m4_carryovers(tmp_path, monkeypatch):
    # orchestrator create_task(start=True) with no Claude account configured ->
    #   {task_id, status: draft, error, note: 'created; do not create it again,
    #   use start_run'}
    # POST /tasks/{id}/queue on a task locked to another runtime -> 409
    # review run's RunSpec (FakeRuntime.started[...][0]) ->
    #   worktrees.readonly_git_env(spec.git_dir, spec.cwd) carries the two
    #   safe.directory entries
    # PRAGMA index_list(runs) lists runs_task
    # write_artifact('m4_carryovers')
    pytest.fail("not built yet")
