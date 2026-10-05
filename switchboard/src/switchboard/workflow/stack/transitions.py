"""Every stack review write (M4b Task 9, spec §11). `*_tx` functions need an
open `core.tx()`; the plain names open one (M4's `_wrap`). Each change writes
its event in the same transaction, on subject `("stack_review", id)` unless
stated, and every state move is a compare-and-set: a lost race changes
nothing and writes no event. Events never carry PR titles, bodies, commit
subjects or finding text.

`stack_snapshots.notified_at` is UNUSED (drift ruling, Task 10): the "review
ready" notice is a recorded `core_to_user` message row, so there is no
`mark_notified_tx`."""

import json
import re
from collections.abc import Sequence
from typing import Any

from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.workflow.stack.types import PrRef, TakenSnapshot
from switchboard.workflow.transitions import Conflict, _in_tx, _wrap

FRESHNESS = ("current", "stale", "unknown")
PERSONA_KEYS = ("pr", "stack")
TRUNCATED = "\n(truncated)"
# `new_id("ss")`: the shape Task 6's verdict schema binds (`snapshot_id`).
SNAPSHOT_ID_RE = re.compile(r"ss_[0-9a-f]{12}")


def _review_exists(core: Core, review_id: str) -> None:
    row = core.conn.execute(
        "SELECT 1 FROM stack_reviews WHERE id = ?", (review_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"stack review {review_id} not found")


def _snapshot_review(core: Core, ss_id: str) -> str:
    row = core.conn.execute(
        "SELECT review_id FROM stack_snapshots WHERE id = ?", (ss_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"stack snapshot {ss_id} not found")
    return row[0]


def _touch(core: Core, review_id: str) -> None:
    core.conn.execute(
        "UPDATE stack_reviews SET updated_at = ? WHERE id = ?", (core.now(), review_id)
    )


def create_review_tx(
    core: Core,
    *,
    repo: str,
    slug: str,
    refs: Sequence[PrRef],
    personas: dict[str, str],
    by: str,
    via: str,
    message_id: str | None = None,
) -> str:
    """A stack review (`sr_…`) for PRs of one repository, in the operator's
    order. Personas are ids keyed `pr` and `stack`. `message_id` (the user
    message that asked, if any) goes on the event for duplicate guards."""
    _in_tx(core)
    refs = list(refs)
    if not refs:
        raise ValueError("a stack review needs at least one PR")
    if any(r.slug != slug for r in refs):
        raise ValueError(f"every PR must be in {slug}")
    numbers = [r.number for r in refs]
    if len(set(numbers)) != len(numbers):
        raise ValueError("a PR is listed twice")
    if (
        not isinstance(personas, dict)
        or set(personas) != set(PERSONA_KEYS)
        or not all(isinstance(v, str) and v for v in personas.values())
    ):
        raise ValueError("personas must be persona ids keyed 'pr' and 'stack'")
    review_id = new_id("sr")
    now = core.now()
    core.conn.execute(
        "INSERT INTO stack_reviews (id, repo, repo_slug, prs_json, personas_json,"
        " created_by, created_via, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            review_id,
            repo,
            slug,
            json.dumps([{"number": r.number, "url": r.url} for r in refs]),
            json.dumps(personas, sort_keys=True),
            by,
            via,
            now,
            now,
        ),
    )
    core._event(
        "stack_review",
        review_id,
        "stack.created",
        repo=repo,
        slug=slug,
        prs=numbers,
        personas=personas,
        by=by,
        via=via,
        message_id=message_id,
    )
    return review_id


def set_draft_task_tx(core: Core, review_id: str, task_id: str) -> None:
    """Attach the draft task (CAS `draft_task_id IS NULL`; `Conflict` when the
    review already has one)."""
    _in_tx(core)
    _review_exists(core, review_id)
    cur = core.conn.execute(
        "UPDATE stack_reviews SET draft_task_id = ?, updated_at = ?"
        " WHERE id = ? AND draft_task_id IS NULL",
        (task_id, core.now(), review_id),
    )
    if cur.rowcount != 1:
        raise Conflict(f"stack review {review_id} already has a draft task")
    core._event("stack_review", review_id, "stack.draft_task", task_id=task_id)


def clear_draft_task_tx(core: Core, review_id: str, task_id: str) -> bool:
    """CAS `draft_task_id = task_id -> NULL`. False (nothing written) when the
    draft was already started or is another task: two starts of one draft
    cannot both admit."""
    _in_tx(core)
    cur = core.conn.execute(
        "UPDATE stack_reviews SET draft_task_id = NULL, updated_at = ?"
        " WHERE id = ? AND draft_task_id = ?",
        (core.now(), review_id, task_id),
    )
    if cur.rowcount != 1:
        return False
    core._event("stack_review", review_id, "stack.draft_cleared", task_id=task_id)
    return True


def _excerpt(body: str, cap: int) -> str:
    if len(body) <= cap:
        return body
    return body[: max(cap, 0)] + TRUNCATED


def insert_snapshot_tx(
    core: Core,
    *,
    review_id: str,
    seq: int,
    task_id: str,
    wf_id: str,
    taken: TakenSnapshot,
    max_body: int,
) -> str:
    """The snapshot row (`taken.id`; freshness `current`, checked and taken
    now) and one row per PR, bodies capped at `max_body`. Event
    `stack.snapshot` on the workflow subject with the digest and the heads.
    A failing PR row (a duplicate number) fails the caller's transaction,
    so no snapshot survives without its PRs. `taken.id` must be a
    `new_id("ss")` (`ValueError` otherwise: no verdict could bind to it)."""
    _in_tx(core)
    if not isinstance(taken.id, str) or not SNAPSHOT_ID_RE.fullmatch(taken.id):
        raise ValueError(
            f"snapshot id {taken.id!r} is not a new_id('ss') (ss_ + 12 hex)"
        )
    now = core.now()
    core.conn.execute(
        "INSERT INTO stack_snapshots (id, review_id, seq, task_id, workflow_id,"
        " digest, base_ref, base_sha, combined_base_sha, top_head_sha,"
        " agent_config_paths_json, freshness, freshness_json, checked_at, taken_at,"
        " trusted_base_sha)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'current', '[]', ?, ?, ?)",
        (
            taken.id,
            review_id,
            seq,
            task_id,
            wf_id,
            taken.digest,
            taken.base_ref,
            taken.base_sha,
            taken.combined_base_sha,
            taken.top_head_sha,
            json.dumps(list(taken.agent_config_paths)),
            now,
            now,
            taken.trusted_base_sha,  # M4b final fix C1
        ),
    )
    for p in taken.prs:
        m = p.meta
        core.conn.execute(
            "INSERT INTO stack_snapshot_prs (snapshot_id, position, number, url,"
            " title, author, state, is_draft, is_cross_repo, base_ref, base_sha,"
            " head_ref, head_sha, diff_base_sha, commits_json, commits_total,"
            " files_json, files_total, insertions, deletions,"
            " agent_config_paths_json, body_excerpt)"
            " VALUES (" + ", ".join("?" * 22) + ")",
            (
                taken.id,
                p.position,
                m.number,
                m.url,
                m.title,
                m.author,
                m.state,
                int(m.is_draft),
                int(m.is_cross_repo),
                m.base_ref,
                p.base_sha,
                m.head_ref,
                m.head_sha,
                p.diff_base_sha,
                json.dumps([{"sha": c.sha, "subject": c.subject} for c in p.commits]),
                p.commits_total,
                json.dumps(
                    [
                        {"path": f.path, "added": f.added, "deleted": f.deleted}
                        for f in p.files
                    ]
                ),
                p.files_total,
                p.insertions,
                p.deletions,
                json.dumps(list(p.agent_config_paths)),
                _excerpt(m.body, max_body),
            ),
        )
    _touch(core, review_id)
    core._event(
        "workflow",
        wf_id,
        "stack.snapshot",
        snapshot_id=taken.id,
        review_id=review_id,
        seq=seq,
        digest=taken.digest,
        prs=[{"number": p.number, "head_sha": p.head_sha} for p in taken.prs],
    )
    return taken.id


def _head_of(facts: Any, n: Any) -> str:
    try:
        return facts.prs[n].head_sha
    except (KeyError, TypeError):
        raise ValueError(f"PR #{n} is not in this snapshot") from None


def record_findings_tx(
    core: Core,
    *,
    snapshot_id: str,
    step_id: str,
    output_id: str,
    body: dict[str, Any],
    facts: Any,
) -> list[str]:
    """One finding per packet (`ref <output>/<packet id>`) and per note
    (`ref <output>/n<i>`, from 1; `kind note`, severity NULL). `reviewed_sha`
    is the PR's head for `pr` scope and the top head for `stack`. `facts` is
    Task 6's `SnapshotFacts` (reads `top_head_sha`, `prs[n].head_sha`).
    A second call for one output is an `IntegrityError` on `ref`; rows are
    never edited. Event `stack.findings` with counts only."""
    _in_tx(core)
    review_id = _snapshot_review(core, snapshot_id)
    row = core.conn.execute(
        "SELECT step_id FROM step_outputs WHERE id = ?", (output_id,)
    ).fetchone()
    if row is None or row[0] != step_id:
        raise ValueError(f"{output_id} is not an output of step {step_id}")
    top = facts.top_head_sha
    rows: list[tuple[Any, ...]] = []
    for p in body.get("packets") or []:
        scope = p["scope"]
        n = p.get("pr_number")
        reviewed = _head_of(facts, n) if scope == "pr" else top
        rows.append(
            (
                f"{output_id}/{p['id']}",
                "packet",
                scope,
                n,
                json.dumps(list(p.get("prs") or [])),
                p.get("commit"),
                reviewed,
                p.get("severity"),
                p.get("file"),
                p.get("line_start"),
                p.get("line_end"),
                p["summary_plain"],
                json.dumps(p, sort_keys=True),
            )
        )
    for i, note in enumerate(body.get("notes") or [], start=1):
        n = note.get("pr_number")
        line = note.get("line")
        rows.append(
            (
                f"{output_id}/n{i}",
                "note",
                "pr" if n is not None else "stack",
                n,
                json.dumps([n] if n is not None else []),
                None,
                _head_of(facts, n) if n is not None else top,
                None,
                note.get("file"),
                line,
                line,
                note["text"],
                json.dumps(note, sort_keys=True),
            )
        )
    now = core.now()
    ids = []
    for r in rows:
        f_id = new_id("sf")
        core.conn.execute(
            "INSERT INTO stack_findings (id, snapshot_id, step_id, output_id, ref,"
            " kind, scope, pr_number, prs_json, commit_sha, reviewed_sha, severity,"
            " file, line_start, line_end, summary_plain, body_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f_id, snapshot_id, step_id, output_id, *r, now),
        )
        ids.append(f_id)
    packets = [r for r in rows if r[1] == "packet"]
    _touch(core, review_id)
    core._event(
        "stack_review",
        review_id,
        "stack.findings",
        snapshot_id=snapshot_id,
        step_id=step_id,
        output_id=output_id,
        packets=len(packets),
        notes=len(rows) - len(packets),
        critical=sum(r[7] == "Critical" for r in packets),
        cross_stack=sum(r[2] == "stack" for r in packets),
    )
    return ids


def set_freshness_tx(
    core: Core,
    ss_id: str,
    *,
    status: str,
    changes: Sequence[dict[str, Any]],
    checked_at: str,
) -> bool:
    """Record a freshness check. Stale is sticky in SQL too: a `current` or
    `unknown` over a `stale` row (a slow check finishing after another) is
    refused, returning False and writing nothing. Event `stack.freshness`."""
    _in_tx(core)
    if status not in FRESHNESS:
        raise ValueError(f"unknown freshness {status!r}; one of {list(FRESHNESS)}")
    review_id = _snapshot_review(core, ss_id)
    changes = list(changes)
    cur = core.conn.execute(
        "UPDATE stack_snapshots SET freshness = ?, freshness_json = ?, checked_at = ?"
        " WHERE id = ? AND (freshness != 'stale' OR ? = 'stale')",
        (status, json.dumps(changes, sort_keys=True), checked_at, ss_id, status),
    )
    if cur.rowcount != 1:
        return False
    core._event(
        "stack_review",
        review_id,
        "stack.freshness",
        snapshot_id=ss_id,
        status=status,
        changes=changes,
        checked_at=checked_at,
    )
    return True


def supersede_snapshot_tx(core: Core, ss_id: str, by_ss_id: str) -> None:
    """CAS `superseded_by IS NULL -> by_ss_id` (`Conflict` when already
    superseded). `by_ss_id` must be another snapshot of the same review."""
    _in_tx(core)
    review_id = _snapshot_review(core, ss_id)
    if by_ss_id == ss_id or _snapshot_review(core, by_ss_id) != review_id:
        raise ValueError(f"{by_ss_id} is not a newer snapshot of {review_id}")
    cur = core.conn.execute(
        "UPDATE stack_snapshots SET superseded_by = ?"
        " WHERE id = ? AND superseded_by IS NULL",
        (by_ss_id, ss_id),
    )
    if cur.rowcount != 1:
        raise Conflict(f"snapshot {ss_id} is already superseded")
    _touch(core, review_id)
    core._event(
        "stack_review", review_id, "stack.superseded", snapshot_id=ss_id, by=by_ss_id
    )


create_review = _wrap(create_review_tx)
set_draft_task = _wrap(set_draft_task_tx)
clear_draft_task = _wrap(clear_draft_task_tx)
insert_snapshot = _wrap(insert_snapshot_tx)
record_findings = _wrap(record_findings_tx)
set_freshness = _wrap(set_freshness_tx)
supersede_snapshot = _wrap(supersede_snapshot_tx)
