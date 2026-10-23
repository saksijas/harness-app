"""`EvalCapture`: the eval instance's `publish` step (P3 Task 3; 008 draft
§2 Option B, swap 3).

It is the real `PublishStep` (the workspace claim, `deliver_tx`, the
`delivered` hooks, `finish_delivered`) with `_publish` replaced. Every
local gate of a real publish runs, in its order:

1. the preconditions (latest candidate, an approving verdict or the
   operator's publish_draft answer);
2. the agent-config gate of a not-approved draft;
3. the laptop `.git/config` guard and the fetch of the target, which is
   local: the instance's insteadOf points it at the mirror;
4. the candidate's base must be in that target;
5. the exfiltration scan of the diff and of the PR title and body;
6. the repo's `before_publish` hooks.

Then, instead of a push and a PR, it writes `<capture_dir>/<task id>/
capture.json` (the candidate, its base and head, the target SHA, the branch
and the clone path) and `candidate.bundle` (base..head) beside it, and
returns a receipt with no URL to anything. The step ends `succeeded` and
the workflow `delivered`; nothing leaves the machine. The base-moved
conflict check is not run: the mirror never moves.

Ways this could publish or lie, written down before the code:
1. a code path that still calls the real push or PR: `_publish` is
   overridden whole, and the eval gh runner refuses every call but the
   login check anyway;
2. a capture for a candidate that is not the one delivered (a crash
   between the files and `deliver_tx` re-runs the step: they are rewritten
   for the step's own candidate);
3. a half-written capture.json or bundle read by the scorer: each is
   written to a temp file and renamed, the bundle first.
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Any

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.workflow import exfil_scan, gitops, transitions
from switchboard.workflow.publication import (
    PublishStep,
    _candidate,
    _descends,
    _Gone,
    _pr_text,
    body_rows,
    exfil_allowed,
    preconditions,
)
from switchboard.workflow.records import Step, WorkflowView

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


class EvalCapture(PublishStep):
    """Records the candidate instead of publishing it."""

    def __init__(self, engine: Any, capture_dir: Path) -> None:
        super().__init__(engine)
        self.capture_dir = capture_dir

    async def _publish(self, view: WorkflowView, step: Step) -> dict | None:
        e, core, wf = self.e, self.e.core, view.workflow
        if not transitions.cas_step(core, step.id, ("pending", "running"), "running"):
            raise _Gone(step.id)
        cand = _candidate(core, view, step)
        if problems := preconditions(core, view, step):
            await self._fail(view, step, "; ".join(problems))
            return None
        if self._needs_agent_config_allow(view, step, cand):
            await self._ask_agent_config_allow(view, step, cand)
            return None
        repo = e.config.repo(view.task.repo)
        worktrees.hold(repo, await worktrees.guard_git_config(core, repo, e.config))
        auth = await e.remote_auth()
        fetched = await asyncio.to_thread(
            gitops.fetch_target, auth, repo, wf.repo_slug, wf.base_ref
        )
        if not await asyncio.to_thread(
            _descends, repo, cand.base_sha, fetched.target_sha
        ):
            await self._fail(
                view,
                step,
                f"the candidate's base {cand.base_sha[:12]} is not in the eval "
                f"target {fetched.target_sha[:12]}; nothing was captured",
            )
            return None
        scan = exfil_scan.ScanResult()
        if not exfil_allowed(core, wf.id, cand, step.input.get("exfil_allowed_by")):
            scan = await asyncio.to_thread(
                exfil_scan.scan_candidate,
                repo,
                cand.base_sha,
                cand.head_sha,
                target=fetched.target_sha,
            )
        keys = tuple(r.linear_team for r in e.config.repos if r.linear_team)
        rows = body_rows(core, view, step, cand, team_keys=keys)
        title, text = await asyncio.to_thread(_pr_text, repo, rows)
        published, digest = await self._scan_pr_text(view, step, cand, title, text)
        if scan.findings or published.findings:
            await self._ask_exfil(
                view, step, cand, scan, published=published, digest=digest
            )
            return None
        if not await e.hooks.before_publish(view, step, cand):
            return None
        not_approved = bool(step.input.get("not_approved"))
        folder = self.capture_dir / view.task.id
        folder.mkdir(parents=True, exist_ok=True)
        bundled = await asyncio.to_thread(
            _bundle,
            repo,
            view.task.id,
            cand.base_sha,
            cand.head_sha,
            folder / BUNDLE,
        )
        _write_json(
            folder / "capture.json",
            {
                "schema": SCHEMA,
                "task_id": view.task.id,
                "workflow_id": wf.id,
                "repo": view.task.repo,
                "clone_path": str(repo.path),
                "branch": wf.branch,
                "candidate_id": cand.id,
                "candidate_seq": cand.seq,
                "head_sha": cand.head_sha,
                "base_sha": cand.base_sha,
                "target_sha": fetched.target_sha,
                "bundle": BUNDLE if bundled else None,
                "not_approved": not_approved,
            },
        )
        return {
            "url": f"eval-capture:{view.task.id}",
            "number": None,
            "head_sha": cand.head_sha,
            "base_ref": wf.base_ref,
            "draft": not_approved,
            "author": AUTHOR,
            "adopted": False,
            "not_approved": not_approved,
        }

    async def _fail(self, view: WorkflowView, step: Step, detail: str) -> None:
        await self.e.fail_step(
            view,
            step,
            error_kind="publish_preconditions",
            detail=detail[:1000],
            actions=["manual", "cancel"],
        )


# 031 Task 12: a composed task's capture (F21). `compose.publish`'s
# ComposeCapture runs every local check of a B push, `open_pr` and
# `finish(pr)`, then writes this instead of reaching GitHub: the same
# `capture.json` schema as `EvalCapture`'s, so the scorer reads it unchanged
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
