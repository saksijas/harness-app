"""A task's plan and notes for the orchestrator (`read_task_notes`).

Names are built by Core from its own rows and directories, never from a path
the model gives: `read_doc` serves only a name `list_docs` returned, exactly.

- `brief`: the task body (plus a delivery's amendments after approval);
- `plan/v<N>`: each accepted plan (its markdown), `approved` marked;
- `step/<seq>-<kind>`: each step output's text or JSON body;
- `review/<seq>`: each verdict's plain summary and packets;
- `kept/<stamp>/<relpath>`: the notes kept when a worktree went
  (core/plan_keep.keep_notes), and `kept/plans/<name>` for the older
  plan.md copies (`<state>/plans/<task_id>/`);
- `live/<relpath>`: the task's live worktree's `.switchboard/` notes, read
  with the same safe walk (no symlinks, one link only, capped);
- (031 Task 10) `<agent_id>/<name>`: a composed task's agents' own documents
  (each agent is a child task), one level only, every agent in ordinal
  order; the kept plan of its approval is `kept/plans/<name>` (B-R31).

Everything returned is worker-written: the tool fences it as
`task_notes_untrusted` and runs only in a user-message wake. Reads are
capped at PAGE characters from `offset`, with `next_offset` to go on.
"""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.core import plan_keep
from switchboard.core.service import Core, NotFound

PAGE = 64 * 1024
LABEL = "task_notes_untrusted"


@dataclass(frozen=True)
class Doc:
    name: str
    kind: str
    size: int
    approved: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name, "kind": self.kind, "size": self.size}
        if self.approved is not None:
            out["approved"] = self.approved
        return out


Loader = Callable[[], str]


def _text(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, indent=2)


def _live_path(core: Core, task: Any) -> Path | None:
    """The task's worktree, else its newest live workspace (a delivery
    before its build), when it is on disk."""
    from switchboard.workflow import records

    paths = [task.worktree] if task.worktree else []
    paths += [w.path for w in reversed(records.live_workspaces(core, task.id))]
    for raw in paths:
        try:
            if os.path.isdir(raw):
                return Path(raw)
        except (OSError, ValueError):
            continue
    return None


def _entries(
    core: Core,
    state_dir: Path,
    task_id: str,
    *,
    nested: bool = True,  # 031 Task 10: a composed task's agents too
    live_dir: Path | None = None,  # 031 Task 10: else _live_path's
) -> list[tuple[Doc, Loader]]:
    from switchboard.workflow import records

    task = core.get_task(task_id)  # NotFound
    wf = records.workflow_for_task(core, task_id)
    out: list[tuple[Doc, Loader]] = []

    def add(name: str, kind: str, text: str, approved: bool | None = None) -> None:
        out.append((Doc(name, kind, len(text), approved), lambda: text))

    brief = task.body or task.title
    if wf is not None and (extra := _amendments_md(core, wf.id)):
        brief = f"{brief}\n\n{extra}"
    add("brief", "brief", brief)
    if wf is not None:
        for n, plan in enumerate(records.accepted_plans(core, wf.id), 1):
            add(
                f"plan/v{plan.version or n}",
                "plan",
                plan.text or "",
                approved=plan.id == wf.approved_plan_id,
            )
        steps = records.steps_of(core, wf.id)
        by_id = {s.id: s for s in steps}
        for s in steps:
            if s.output_id is None:
                continue
            o = records.get_output(core, s.output_id)
            body = o.text if o.body is None else _json(o.body)
            add(f"step/{s.seq}-{s.kind}", "step", body or "")
        for cand in records.candidates_of(core, wf.id):
            for v in records.verdicts_of(core, cand.id):
                seq = by_id[v.step_id].seq if v.step_id in by_id else 0
                text = _json(
                    {
                        "verdict": v.verdict,
                        "status": v.status,
                        "summary_plain": v.summary_plain,
                        "packets": v.packets,
                    }
                )
                add(f"review/{seq}", "review", text)
    seqs = (
        {s.id: s.seq for s in records.steps_of(core, wf.id)} if wf is not None else {}
    )

    def order(rel: str) -> tuple[int, int, str]:
        """Top-level notes first, then each step's outputs in step order."""
        parts = rel.split("/")
        if len(parts) == 3 and parts[0] == plan_keep.OUT_DIR:
            return 1, seqs.get(parts[1], len(seqs) + 1), rel
        return 0, 0, rel

    kept = plan_keep.list_notes(state_dir, task_id)
    for note in sorted(kept, key=lambda n: (n.stamp, *order(n.rel))):

        def load(note: plan_keep.KeptNote = note) -> str:
            got = plan_keep.read_kept(state_dir, task_id, note.stamp, note.rel)
            return _text(got or b"")

        out.append((Doc(f"kept/{note.stamp}/{note.rel}", "kept", note.size), load))
    for saved in plan_keep.list_plans(state_dir, task_id):

        def load_plan(name: str = saved.name) -> str:
            return plan_keep.read_saved(state_dir, task_id, name) or ""

        out.append((Doc(f"kept/plans/{saved.name}", "kept", saved.size), load_plan))
    live = _live_path(core, task) or live_dir  # 031 Task 10: live_dir
    if live is not None:
        try:
            notes = plan_keep.read_notes(live)
        except OSError:
            notes = []
        for rel, data in sorted(notes, key=lambda n: order(n[0])):
            add(f"live/{rel}", "live", _text(data))
    # 031 Task 10
    if nested and wf is not None and wf.kind == "composed":
        out += _agent_entries(core, state_dir, task_id)
    # end 031 Task 10
    # one entry per name (the first wins: a duplicate is never a second file)
    seen: set[str] = set()
    unique = []
    for doc, loader in out:
        if doc.name not in seen:
            seen.add(doc.name)
            unique.append((doc, loader))
    return unique


# 031 Task 10
def _agent_entries(
    core: Core, state_dir: Path, task_id: str
) -> list[tuple[Doc, Loader]]:
    """Each agent's own documents (`_entries` of its child task, not
    nested), named `<agent_id>/<name>`. An agent whose child has no
    worktree on record has its live notes read from its current run's."""
    from dataclasses import replace

    from switchboard.compose import records as compose_records

    out: list[tuple[Doc, Loader]] = []
    for agent in compose_records.agents(core, task_id):
        run = core.get_run(agent.run_id) if agent.run_id else None
        live_dir = None
        if run is not None and run.worktree and os.path.isdir(run.worktree):
            live_dir = Path(run.worktree)
        for doc, loader in _entries(
            core, state_dir, agent.agent_id, nested=False, live_dir=live_dir
        ):
            out.append((replace(doc, name=f"{agent.agent_id}/{doc.name}"), loader))
    return out


# end 031 Task 10


# 031 Task 14: a delivery's notes after approval (amend_delivery, gone with
# Deliver), read from its history for its brief
AMENDMENTS_MAX = 20


def _amendments_md(core: Core, wf_id: str) -> str:
    """The brief's `## Amendments after approval` section ("" with none)."""
    rows = core.conn.execute(
        "SELECT at, data_json FROM events WHERE subject_type = 'workflow'"
        " AND subject_id = ? AND kind = 'workflow.amended' ORDER BY id LIMIT ?",
        (wf_id, AMENDMENTS_MAX),
    ).fetchall()
    if not rows:
        return ""
    lines = ["## Amendments after approval", ""]
    for n, row in enumerate(rows, 1):
        note = json.loads(row["data_json"]).get("note", "")
        lines.append(f"{n}. ({row['at']}) {note}")
    return "\n".join(lines)


# end 031 Task 14


def list_docs(core: Core, state_dir: Path, task_id: str) -> list[Doc]:
    """Every document of the task, by the names Core builds. NotFound for an
    unknown task."""
    return [doc for doc, _ in _entries(core, state_dir, task_id)]


def read_doc(
    core: Core, state_dir: Path, task_id: str, name: str, offset: int = 0
) -> dict[str, Any]:
    """One document's text from `offset` (at most PAGE characters), fenced.
    NotFound for a name `list_docs` does not return."""
    from switchboard.workflow.prompting import fence

    if offset < 0:
        raise ValueError("offset must be 0 or more")
    for doc, loader in _entries(core, state_dir, task_id):
        if doc.name != name:
            continue
        text = loader()
        chunk = text[offset : offset + PAGE]
        end = offset + len(chunk)
        return {
            "task_id": task_id,
            "name": doc.name,
            "kind": doc.kind,
            "size": len(text),
            "offset": offset,
            "next_offset": end if end < len(text) else None,
            "text": fence(LABEL, chunk),
        }
    raise NotFound(f"{name} is not a document of task {task_id}")
