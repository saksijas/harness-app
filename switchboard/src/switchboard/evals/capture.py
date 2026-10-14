"""`EvalCapture`: the eval instance's `publish` step (P3 Task 3; 008 draft
§2 Option B, swap 3).

It is the real `PublishStep` (the workspace claim, `deliver_tx`, the
`delivered` hooks, `finish_delivered`) with `_publish` replaced: instead of
a fetch, push and PR it writes the candidate SHA to
`<capture_dir>/<task id>/capture.json` and returns a receipt with no URL to
anything. The step ends `succeeded` and the workflow `delivered`; nothing
leaves the machine. The preconditions (latest candidate, verdict or the
operator's publish_draft answer) and the agent-config gate of a
not-approved draft run as they do in a real publish, so an eval measures
the same gates.

Ways this could publish or lie, written down before the code:
1. a code path that still calls the real `_publish` (fetch, push, gh):
   `_publish` is overridden whole, and the eval gh runner refuses every
   call but the login check anyway;
2. a capture for a candidate that is not the one delivered (a crash
   between the file and `deliver_tx` re-runs the step: the file is
   rewritten for the step's own candidate);
3. a half-written capture.json read by the scorer: written to a temp
   file and renamed.
"""

import json
import os
from pathlib import Path
from typing import Any

from switchboard.workflow import transitions
from switchboard.workflow.publication import (
    PublishStep,
    _candidate,
    _Gone,
    preconditions,
)
from switchboard.workflow.records import Step, WorkflowView

SCHEMA = "switchboard.eval_capture/1"
AUTHOR = "switchboard-eval"


def capture_path(capture_dir: Path, task_id: str) -> Path:
    return capture_dir / task_id / "capture.json"


def read_capture(capture_dir: Path, task_id: str) -> dict[str, Any] | None:
    path = capture_path(capture_dir, task_id)
    if not path.exists():
        return None
    return json.loads(path.read_text())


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
            await e.fail_step(
                view,
                step,
                error_kind="publish_preconditions",
                detail="; ".join(problems),
                actions=["manual", "cancel"],
            )
            return None
        if self._needs_agent_config_allow(view, step, cand):
            await self._ask_agent_config_allow(view, step, cand)
            return None
        not_approved = bool(step.input.get("not_approved"))
        record = {
            "schema": SCHEMA,
            "task_id": view.task.id,
            "workflow_id": wf.id,
            "repo": view.task.repo,
            "candidate_id": cand.id,
            "candidate_seq": cand.seq,
            "head_sha": cand.head_sha,
            "base_sha": cand.base_sha,
            "not_approved": not_approved,
        }
        path = capture_path(self.capture_dir, view.task.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record, sort_keys=True, indent=2) + "\n")
        os.replace(tmp, path)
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
