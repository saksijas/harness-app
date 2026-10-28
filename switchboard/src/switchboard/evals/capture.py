"""The eval instance's capture of a composed task's publication (P3 Task 3;
008 draft §2 Option B, swap 3; 031 Task 12, F21).

`compose.publish.ComposeCapture` runs every local check of a B push,
`open_pr` and `finish(pr)`, then calls `write_composed` instead of reaching
GitHub: `<capture_dir>/<task id>/capture.json` (the branch, its base and
head, the target SHA, the pushes and the PR request) and `candidate.bundle`
(base..head) beside it. Nothing leaves the machine. 031 Task 14: Deliver's
`EvalCapture` (its publish step, swapped) went with Deliver.

Ways this could publish or lie, written down before the code:
1. a half-written capture.json or bundle read by the scorer: each is
   written to a temp file and renamed, the bundle first;
2. a capture read for another task: the path is the task's own folder.
"""

import json
import os
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.workflow import gitops

SCHEMA = "switchboard.eval_capture/1"
AUTHOR = "switchboard-eval"
BUNDLE = "candidate.bundle"


def capture_path(capture_dir: Path, task_id: str) -> Path:
    return capture_dir / task_id / "capture.json"


def read_capture(capture_dir: Path, task_id: str) -> dict[str, Any] | None:
    path = capture_path(capture_dir, task_id)
    if not path.exists():
        return None
    return json.loads(path.read_text())


def _bundle(repo: RepoConfig, task_id: str, base: str, head: str, dest: Path) -> bool:
    """`base..head` as a git bundle at `dest` (False: nothing to bundle, the
    head is the base). Blocking; pinned daemon git on the eval clone."""
    if base == head:
        return False
    ref = f"refs/switchboard/eval-capture/{task_id}"
    code, _, err = gitops._git_raw(repo, ["update-ref", ref, gitops._sha(head)])
    if code != 0:
        raise worktrees.WorktreeError(f"git update-ref failed: {err.strip()}")
    tmp = dest.with_name(dest.name + ".tmp")
    code, _, err = gitops._git_raw(
        repo, ["bundle", "create", "--quiet", str(tmp), f"{gitops._sha(base)}..{ref}"]
    )
    if code != 0:
        raise worktrees.WorktreeError(f"git bundle create failed: {err.strip()}")
    os.replace(tmp, dest)
    return True


def _write_json(path: Path, record: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
    os.replace(tmp, path)


# 031 Task 12: a composed task's capture (F21). `compose.publish`'s
# ComposeCapture runs every local check of a B push, `open_pr` and
# `finish(pr)`, then writes this instead of reaching GitHub: the same
# `capture.json` schema Deliver's capture wrote, so the scorer reads it unchanged
# (no candidate: `candidate_id`, `candidate_seq` null; never a not-approved
# draft), plus the pushes it recorded and, once `open_pr` ran, the PR
# request. Same writes as above: the bundle first, each file renamed into
# place.
def write_composed(
    capture_dir: Path,
    task_id: str,
    *,
    workflow_id: str,
    repo: RepoConfig,
    branch: str,
    base_sha: str,
    head_sha: str,
    target_sha: str,
    pushes: list[dict[str, Any]],
    pr: dict[str, Any] | None,
) -> dict[str, Any]:
    """`<capture_dir>/<task_id>/capture.json` (and `base..head` as the
    bundle). Blocking; the record written."""
    folder = capture_dir / task_id
    folder.mkdir(parents=True, exist_ok=True)
    bundled = _bundle(repo, task_id, base_sha, head_sha, folder / BUNDLE)
    record = {
        "schema": SCHEMA,
        "task_id": task_id,
        "workflow_id": workflow_id,
        "repo": repo.alias,
        "clone_path": str(repo.path),
        "branch": branch,
        "candidate_id": None,
        "candidate_seq": None,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "target_sha": target_sha,
        "bundle": BUNDLE if bundled else None,
        "not_approved": False,
        "pushes": pushes,
        "pr": pr,
    }
    _write_json(folder / "capture.json", record)
    return record


# end 031 Task 12
