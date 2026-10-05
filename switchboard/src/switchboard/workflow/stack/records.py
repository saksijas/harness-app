"""Stack review rows and their readers (M4b Task 9, spec §11). Plain SELECTs
on the event-loop thread; they never write. Every write lives in
`workflow/stack/transitions.py`."""

import json
import sqlite3
from typing import Any

from switchboard.core import persona_store
from switchboard.core.service import Core, NotFound
from switchboard.workflow import records
from switchboard.workflow.stack.types import (
    Commit,
    FindingRow,
    SnapshotPrRow,
    SnapshotRow,
    StackReviewRow,
    StackView,
    StepVerdict,
)

# --- row mappers -------------------------------------------------------------


def _json(raw: str | None) -> Any:
    return json.loads(raw) if raw is not None else None


def review_row(row: sqlite3.Row) -> StackReviewRow:
    return StackReviewRow(
        id=row["id"],
        repo=row["repo"],
        repo_slug=row["repo_slug"],
        prs=tuple(_json(row["prs_json"])),
        personas=_json(row["personas_json"]),
        draft_task_id=row["draft_task_id"],
        created_by=row["created_by"],
        created_via=row["created_via"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def snapshot_row(row: sqlite3.Row) -> SnapshotRow:
    return SnapshotRow(
        id=row["id"],
        review_id=row["review_id"],
        seq=row["seq"],
        task_id=row["task_id"],
        workflow_id=row["workflow_id"],
        digest=row["digest"],
        base_ref=row["base_ref"],
        base_sha=row["base_sha"],
        combined_base_sha=row["combined_base_sha"],
        top_head_sha=row["top_head_sha"],
        agent_config_paths=tuple(_json(row["agent_config_paths_json"])),
        freshness=row["freshness"],
        changes=tuple(_json(row["freshness_json"])),
        checked_at=row["checked_at"],
        notified_at=row["notified_at"],  # UNUSED (drift ruling, Task 10)
        superseded_by=row["superseded_by"],
        taken_at=row["taken_at"],
        trusted_base_sha=row["trusted_base_sha"],  # M4b final fix C1
    )


def snapshot_pr_row(row: sqlite3.Row) -> SnapshotPrRow:
    return SnapshotPrRow(
        snapshot_id=row["snapshot_id"],
        position=row["position"],
        number=row["number"],
        url=row["url"],
        title=row["title"],
        author=row["author"],
        state=row["state"],
        is_draft=bool(row["is_draft"]),
        is_cross_repo=bool(row["is_cross_repo"]),
        base_ref=row["base_ref"],
        base_sha=row["base_sha"],
        head_ref=row["head_ref"],
        head_sha=row["head_sha"],
        diff_base_sha=row["diff_base_sha"],
        commits=tuple(
            Commit(c["sha"], c["subject"]) for c in _json(row["commits_json"])
        ),
        commits_total=row["commits_total"],
        files=tuple(_json(row["files_json"])),
        files_total=row["files_total"],
        insertions=row["insertions"],
        deletions=row["deletions"],
        agent_config_paths=tuple(_json(row["agent_config_paths_json"])),
        body_excerpt=row["body_excerpt"],
    )


def finding_row(row: sqlite3.Row) -> FindingRow:
    return FindingRow(
        id=row["id"],
        snapshot_id=row["snapshot_id"],
        step_id=row["step_id"],
        output_id=row["output_id"],
        ref=row["ref"],
        kind=row["kind"],
        scope=row["scope"],
        pr_number=row["pr_number"],
        prs=tuple(_json(row["prs_json"])),
        commit_sha=row["commit_sha"],
        reviewed_sha=row["reviewed_sha"],
        severity=row["severity"],
        file=row["file"],
        line_start=row["line_start"],
        line_end=row["line_end"],
        summary_plain=row["summary_plain"],
        body=_json(row["body_json"]),
        created_at=row["created_at"],
    )


# --- readers -------------------------------------------------------------------


def _one(core: Core, sql: str, args: tuple[Any, ...]) -> sqlite3.Row | None:
    return core.conn.execute(sql, args).fetchone()


def get_review(core: Core, review_id: str) -> StackReviewRow:
    row = _one(core, "SELECT * FROM stack_reviews WHERE id = ?", (review_id,))
    if row is None:
        raise NotFound(f"stack review {review_id} not found")
    return review_row(row)


def reviews_page(core: Core, limit: int = 50) -> list[StackReviewRow]:
    """Newest first."""
    rows = core.conn.execute(
        "SELECT * FROM stack_reviews ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (limit,),
    )
    return [review_row(r) for r in rows]


def review_for_task(core: Core, task_id: str) -> StackReviewRow | None:
    """The review a task belongs to: through its snapshot, or as the draft."""
    row = _one(
        core,
        "SELECT r.* FROM stack_reviews r JOIN stack_snapshots s ON s.review_id = r.id"
        " WHERE s.task_id = ?",
        (task_id,),
    ) or _one(core, "SELECT * FROM stack_reviews WHERE draft_task_id = ?", (task_id,))
    return review_row(row) if row else None


def get_snapshot(core: Core, ss_id: str) -> SnapshotRow:
    row = _one(core, "SELECT * FROM stack_snapshots WHERE id = ?", (ss_id,))
    if row is None:
        raise NotFound(f"stack snapshot {ss_id} not found")
    return snapshot_row(row)


def snapshots_of(core: Core, review_id: str) -> list[SnapshotRow]:
    """Newest (highest seq) first."""
    rows = core.conn.execute(
        "SELECT * FROM stack_snapshots WHERE review_id = ? ORDER BY seq DESC",
        (review_id,),
    )
    return [snapshot_row(r) for r in rows]


def latest_snapshot(core: Core, review_id: str) -> SnapshotRow | None:
    row = _one(
        core,
        "SELECT * FROM stack_snapshots WHERE review_id = ? ORDER BY seq DESC LIMIT 1",
        (review_id,),
    )
    return snapshot_row(row) if row else None


def snapshot_for_workflow(core: Core, wf_id: str) -> SnapshotRow | None:
    row = _one(core, "SELECT * FROM stack_snapshots WHERE workflow_id = ?", (wf_id,))
    return snapshot_row(row) if row else None


def snapshot_prs(core: Core, ss_id: str) -> list[SnapshotPrRow]:
    """Bottom (position 1) first."""
    rows = core.conn.execute(
        "SELECT * FROM stack_snapshot_prs WHERE snapshot_id = ? ORDER BY position",
        (ss_id,),
    )
    return [snapshot_pr_row(r) for r in rows]


def snapshot_pr(core: Core, ss_id: str, position: int) -> SnapshotPrRow:
    row = _one(
        core,
        "SELECT * FROM stack_snapshot_prs WHERE snapshot_id = ? AND position = ?",
        (ss_id, position),
    )
    if row is None:
        raise NotFound(f"stack snapshot {ss_id} has no PR at position {position}")
    return snapshot_pr_row(row)


def findings_of(core: Core, ss_id: str) -> list[FindingRow]:
    """By step seq, then in the verdict's own order (packets, then notes).
    Insertion order rather than `ref`: refs sort `p10` before `p2`."""
    rows = core.conn.execute(
        "SELECT f.* FROM stack_findings f JOIN workflow_steps s ON s.id = f.step_id"
        " WHERE f.snapshot_id = ? ORDER BY s.seq, f.rowid",
        (ss_id,),
    )
    return [finding_row(r) for r in rows]


def step_verdicts(core: Core, wf_id: str) -> list[StepVerdict]:
    """The accepted `stack_verdict` outputs of a workflow's steps, by step."""
    rows = core.conn.execute(
        "SELECT o.step_id, o.body_json FROM step_outputs o"
        " JOIN workflow_steps s ON s.id = o.step_id"
        " WHERE s.workflow_id = ? AND o.kind = 'stack_verdict'"
        " AND o.status = 'accepted' ORDER BY s.seq, o.created_at, o.rowid",
        (wf_id,),
    )
    out = []
    for r in rows:
        body = _json(r["body_json"]) or {}
        out.append(
            StepVerdict(
                step_id=r["step_id"],
                scope=body.get("scope", ""),
                pr_number=body.get("pr_number"),
                verdict=body.get("verdict", ""),
                summary_plain=body.get("summary_plain", ""),
            )
        )
    return out


def facts_for(core: Core, ss: SnapshotRow) -> Any:
    """`SnapshotFacts` (Task 6) of a stored snapshot. Imported lazily."""
    from switchboard.workflow.stack.verdicts import SnapshotFacts

    slug = get_review(core, ss.review_id).repo_slug
    return SnapshotFacts.from_rows(slug, ss, snapshot_prs(core, ss.id))


# --- the view --------------------------------------------------------------------


def _persona_name(core: Core, persona_id: str) -> str:
    try:
        p = persona_store.get_persona(core, persona_id)
    except NotFound:
        return f"unknown persona {persona_id}"
    return f"{p.name} ({p.runtime})"


def persona_label(core: Core, personas: dict[str, str]) -> str:
    """ "<pr persona> (<runtime>)", plus " / <stack persona>" when it differs."""
    pr, stack = personas.get("pr"), personas.get("stack")
    ids = [pr] + ([stack] if stack != pr else [])
    return " / ".join(_persona_name(core, i) for i in ids if i)


def _step_states(steps: list[records.Step], prs: list[SnapshotPrRow]) -> dict[str, str]:
    """`pr:<number>` per review_pr step and `stack` for review_combined; a
    later step (a retry) wins over an earlier one."""
    by_pos = {p.position: p.number for p in prs}
    out: dict[str, str] = {}
    for s in steps:  # by seq
        if s.kind == "review_pr":
            n = s.input.get("pr_number") or by_pos.get(s.input.get("position"))
            if n is not None:
                out[f"pr:{n}"] = s.state
        elif s.kind == "review_combined":
            out["stack"] = s.state
    return out


def _read_view(core: Core, review_id: str, snapshot_id: str | None) -> StackView:
    review = get_review(core, review_id)
    history = tuple(snapshots_of(core, review_id))
    if snapshot_id is None:
        snap = history[0] if history else None
    else:
        snap = next((s for s in history if s.id == snapshot_id), None)
        if snap is None:
            raise NotFound(f"stack review {review_id} has no snapshot {snapshot_id}")
    label = persona_label(core, review.personas)
    if snap is None:
        wf = (
            records.workflow_for_task(core, review.draft_task_id)
            if review.draft_task_id
            else None
        )
        return StackView(
            review=review,
            snapshot=None,
            prs=(),
            findings=(),
            verdicts=(),
            workflow_status=wf.status if wf else None,
            step_states={},
            history=history,
            persona_label=label,
        )
    prs = snapshot_prs(core, snap.id)
    wf = records.get_workflow(core, snap.workflow_id)
    return StackView(
        review=review,
        snapshot=snap,
        prs=tuple(prs),
        findings=tuple(findings_of(core, snap.id)),
        verdicts=tuple(step_verdicts(core, wf.id)),
        workflow_status=wf.status,
        step_states=_step_states(records.steps_of(core, wf.id), prs),
        history=history,
        persona_label=label,
    )


def load_stack_view(
    core: Core, review_id: str, snapshot_id: str | None = None
) -> StackView:
    """One consistent read (`BEGIN DEFERRED`; none inside a caller's
    transaction). The newest snapshot unless `snapshot_id` names one of this
    review's; another review's snapshot is `NotFound`."""
    if core.conn.in_transaction:
        return _read_view(core, review_id, snapshot_id)
    core.conn.execute("BEGIN DEFERRED")
    try:
        view = _read_view(core, review_id, snapshot_id)
        core.conn.execute("COMMIT")
        return view
    except BaseException:
        if core.conn.in_transaction:
            core.conn.execute("ROLLBACK")
        raise


def ready_reviews(
    core: Core, *, since: str, limit: int = 20
) -> list[tuple[StackReviewRow, SnapshotRow]]:
    """For the inbox: each review's latest snapshot, when its workflow is
    `completed` and it was taken at or after `since`; newest first."""
    rows = core.conn.execute(
        "SELECT s.* FROM stack_snapshots s JOIN workflows w ON w.id = s.workflow_id"
        " WHERE w.status = 'completed' AND s.taken_at >= ?"
        " AND s.seq = (SELECT MAX(seq) FROM stack_snapshots x"
        "              WHERE x.review_id = s.review_id)"
        " ORDER BY s.taken_at DESC, s.rowid DESC LIMIT ?",
        (since, limit),
    )
    snaps = [snapshot_row(r) for r in rows]
    return [(get_review(core, s.review_id), s) for s in snaps]
