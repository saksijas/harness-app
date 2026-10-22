"""031 Task 5: `approval.publish_refusal`, the plan half of the one check
every composed publish makes (B-R4), in isolation over a real git repo.

Ways it could pass a publish it must refuse, written before the code:
1. no approval (no plan, or a plan asked but not approved) passes;
2. a SHA whose history does not hold the approved plan commit passes (a
   branch rewritten under it, or one that never had it);
3. the plan file's blob at the SHA differs (edited after approval) and it
   passes;
4. the plan file is gone at the SHA (renamed or deleted) and it passes, or
   the missing path raises instead of refusing;
5. another task's approval counts for this task;
6. an unreadable SHA (not in the repo) passes or raises.
And the positive control: the approved commit itself, and a descendant
that keeps the blob, pass (None).
"""

import subprocess
from pathlib import Path

import pytest

from switchboard.compose import admit, approval, records
from switchboard.core.service import Core
from tests.test_worktrees import _ENV, make_repo

PLAN_PATH = "docs/plans/login.md"


def git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd, check=True, capture_output=True, text=True, env=_ENV,
    ).stdout.strip()  # fmt: skip


def commit(path: Path, files: dict[str, str | None], message: str = "c") -> str:
    for name, text in files.items():
        f = path / name
        if text is None:
            git("rm", "-q", name, cwd=path)
            continue
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)
        git("add", name, cwd=path)
    git("commit", "-q", "-m", message, cwd=path)
    return git("rev-parse", "HEAD", cwd=path)


@pytest.fixture
def setup(core: Core, config):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    repo = make_repo(config.repos[0].path)

    def composed(title: str) -> str:
        got = admit.admit_composed(
            core, config, title=title, repo="app", goal="g",
            started_by="operator", origin="dashboard",
        )  # fmt: skip
        assert got.task is not None, got.error
        return got.task.id

    return core, repo, composed


def approve(core: Core, repo, task_id: str, sha: str, *, approved: bool = True) -> None:
    blob = git("rev-parse", f"{sha}:{PLAN_PATH}", cwd=repo.path)
    with core.tx():
        records.update_tx(
            core, task_id, plan_ref=f"t_agent:{PLAN_PATH}", plan_commit=sha,
            plan_blob=blob, plan_approved_at=core.now() if approved else None,
            plan_approved_by="operator" if approved else None,
        )  # fmt: skip


def refusal(core: Core, repo, task_id: str, sha: str) -> str | None:
    return approval.publish_refusal(core, task_id, repo=repo, sha=sha)


def test_approved_plan_passes_at_its_commit_and_descendants(setup):
    core, repo, composed = setup
    t = composed("Login")
    plan = commit(repo.path, {PLAN_PATH: "# Plan\n"})
    approve(core, repo, t, plan)
    assert refusal(core, repo, t, plan) is None
    later = commit(repo.path, {"app.py": "x = 1\n"})
    assert refusal(core, repo, t, later) is None


def test_no_approval_refuses(setup):
    core, repo, composed = setup
    t = composed("Login")
    plan = commit(repo.path, {PLAN_PATH: "# Plan\n"})
    assert refusal(core, repo, t, plan) == approval.NO_PLAN.format(id=t)
    approve(core, repo, t, plan, approved=False)  # asked, not approved
    assert refusal(core, repo, t, plan) == approval.NO_PLAN.format(id=t)


def test_commit_not_in_history_refuses(setup):
    core, repo, composed = setup
    t = composed("Login")
    base = git("rev-parse", "HEAD", cwd=repo.path)
    plan = commit(repo.path, {PLAN_PATH: "# Plan\n"})
    approve(core, repo, t, plan)
    git("checkout", "-q", "-b", "rewritten", base, cwd=repo.path)
    other = commit(repo.path, {PLAN_PATH: "# Plan\n"}, "rewritten")  # other history
    assert refusal(core, repo, t, other) == approval.PLAN_NOT_IN_HISTORY


def test_blob_changed_refuses(setup):
    core, repo, composed = setup
    t = composed("Login")
    plan = commit(repo.path, {PLAN_PATH: "# Plan\n"})
    approve(core, repo, t, plan)
    edited = commit(repo.path, {PLAN_PATH: "# Plan\n\nAnd more.\n"})
    assert refusal(core, repo, t, edited) == approval.PLAN_CHANGED.format(
        path=PLAN_PATH
    )


def test_renamed_or_deleted_plan_refuses(setup):
    core, repo, composed = setup
    t = composed("Login")
    plan = commit(repo.path, {PLAN_PATH: "# Plan\n"})
    approve(core, repo, t, plan)
    moved = commit(repo.path, {"docs/plans/login-2.md": "# Plan\n", PLAN_PATH: None})
    assert refusal(core, repo, t, moved) == approval.PLAN_CHANGED.format(path=PLAN_PATH)


def test_other_tasks_approval_does_not_count(setup):
    core, repo, composed = setup
    mine, other = composed("Mine"), composed("Other")
    plan = commit(repo.path, {PLAN_PATH: "# Plan\n"})
    approve(core, repo, other, plan)
    assert refusal(core, repo, other, plan) is None
    assert refusal(core, repo, mine, plan) == approval.NO_PLAN.format(id=mine)


def test_unknown_sha_refuses(setup):
    core, repo, composed = setup
    t = composed("Login")
    plan = commit(repo.path, {PLAN_PATH: "# Plan\n"})
    approve(core, repo, t, plan)
    assert refusal(core, repo, t, "f" * 40) == approval.PLAN_NOT_IN_HISTORY
