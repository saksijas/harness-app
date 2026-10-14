"""`gh_issues` rows: readers and `*_tx` writers (P2b Task 6; modelled on
`linear/records.py`).

Every writer runs inside the caller's `core.tx()` (they assert it) and writes
its event in the same transaction: subject `gh_issue`, id = the issue's node
id. Events carry `owner/repo#N`, intake states, reasons Switchboard wrote and
part names; never issue text (the browser stream shows every event's data).
Rows are never deleted, except the row of a manual pick M4's admission
refused in the same call (`forget_unlinked_tx`); `task_id`, once set, never
changes.

Readers take a `Core` or a bare `sqlite3.Connection` (the API reads with
either).

Op rows (`gh_issue_ops`) belong to the outbox (Task 7).
"""

import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from switchboard.core.service import Core
from switchboard.github_issues.brief import issue_title
from switchboard.github_issues.models import GhIssue

__all__ = [
    "INTAKE_STATES",
    "GhIssueConflict",
    "GhIssueRow",
    "GhPickRefused",
    "issue_for_task",
    "issues",
    "set_intake_tx",
    "upsert_issue_tx",
]

INTAKE_STATES = (
    "new",
    "waiting_slot",
    "needs_confirmation",
    "refused",
    "admitted",
    "closed",
)
UNROUTABLE = "unroutable"  # a refusal reason (manual picks), not a state
OPEN_STATUSES = ("draft", "active", "waiting_operator")


class GhIssueConflict(Exception):
    """The operator's act conflicts with the issue's state (a 409): not
    waiting for confirmation, no free slot, already delivered."""


class GhPickRefused(Exception):
    """A manual pick or Start that cannot go ahead (a 4xx with reason and
    fix). `code` names the refusal (`unroutable`, `bad_ref`, `github`,
    `paused`, `admission`). Defined here so the API imports it without the
    poller."""

    def __init__(self, reason: str, fix: str, *, code: str = "refused") -> None:
        super().__init__(f"{reason}; fix: {fix}")
        self.reason = reason
        self.fix = fix
        self.code = code


@dataclass(frozen=True)
class GhIssueRow:
    node_id: str
    repo: str
    slug: str
    number: int
    url: str
    title: str
    state: str
    state_reason: str | None
    assigned_to_operator: bool
    labelled: bool
    label_added_by_operator: bool | None
    label_event_id: str | None
    label_actor: str | None
    intake: str
    reason: str | None
    fix: str | None
    task_id: str | None
    gh_updated_at: str
    captured: dict | None
    content_sha256: str | None
    changed_at: str | None
    changes: list[str]
    detached: str | None
    notified: list[str]
    first_seen_at: str
    updated_at: str

    @property
    def label(self) -> str:
        """`owner/repo#N`: what notices, events and agents may show."""
        return f"{self.slug}#{self.number}"

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "GhIssueRow":
        mine = r["label_added_by_operator"]
        return cls(
            node_id=r["node_id"],
            repo=r["repo"],
            slug=r["slug"],
            number=int(r["number"]),
            url=r["url"],
            title=r["title"],
            state=r["state"],
            state_reason=r["state_reason"],
            assigned_to_operator=bool(r["assigned_to_operator"]),
            labelled=bool(r["labelled"]),
            label_added_by_operator=None if mine is None else bool(mine),
            label_event_id=r["label_event_id"],
            label_actor=r["label_actor"],
            intake=r["intake"],
            reason=r["reason"],
            fix=r["fix"],
            task_id=r["task_id"],
            gh_updated_at=r["gh_updated_at"],
            captured=json.loads(r["captured_json"]) if r["captured_json"] else None,
            content_sha256=r["content_sha256"],
            changed_at=r["changed_at"],
            changes=list(json.loads(r["changes_json"])),
            detached=r["detached"],
            notified=list(json.loads(r["notified_json"])),
            first_seen_at=r["first_seen_at"],
            updated_at=r["updated_at"],
        )


# --- readers -------------------------------------------------------------------


def _conn(db: Core | sqlite3.Connection) -> sqlite3.Connection:
    return db.conn if isinstance(db, Core) else db


def get_issue(db: Core | sqlite3.Connection, node_id: str) -> GhIssueRow | None:
    r = _conn(db).execute("SELECT * FROM gh_issues WHERE node_id = ?", (node_id,))
    row = r.fetchone()
    return GhIssueRow.from_row(row) if row else None


def issue_for_task(db: Core | sqlite3.Connection, task_id: str) -> GhIssueRow | None:
    r = _conn(db).execute("SELECT * FROM gh_issues WHERE task_id = ?", (task_id,))
    row = r.fetchone()
    return GhIssueRow.from_row(row) if row else None


def issues(
    db: Core | sqlite3.Connection,
    *,
    intake: Collection[str] | None = None,
    limit: int = 200,
) -> list[GhIssueRow]:
    """Oldest first (`first_seen_at`), optionally only some intake states."""
    conn = _conn(db)
    if intake is None:
        rows = conn.execute(
            "SELECT * FROM gh_issues ORDER BY first_seen_at, rowid LIMIT ?", (limit,)
        )
    else:
        states = tuple(intake)
        if not states:
            return []
        marks = ",".join("?" * len(states))
        rows = conn.execute(
            f"SELECT * FROM gh_issues WHERE intake IN ({marks})"
            " ORDER BY first_seen_at, rowid LIMIT ?",
            (*states, limit),
        )
    return [GhIssueRow.from_row(r) for r in rows]


def reconsider_rows(core: Core, *, limit: int) -> list[GhIssueRow]:
    """Undelivered rows the poller decides again without a GitHub update,
    each group oldest first on its own `limit` (so none crowds another
    out): `waiting_slot` (a freed slot goes to the oldest), `new` (a crash
    or a failed read before the decision, or an update seen again), then
    `refused` (M4's admission may pass now). Only rows that can auto-admit
    (assigned and labelled when last seen)."""
    can = "task_id IS NULL AND assigned_to_operator = 1 AND labelled = 1"
    out: list[sqlite3.Row] = []
    for state in ("waiting_slot", "new", "refused"):
        out += core.conn.execute(
            f"SELECT * FROM gh_issues WHERE {can} AND intake = ?"
            " ORDER BY first_seen_at, rowid LIMIT ?",
            (state, limit),
        ).fetchall()
    return [GhIssueRow.from_row(r) for r in out]


def drafts_to_retry(core: Core) -> list[GhIssueRow]:
    """Admitted rows whose start failed after the task existed (a reason is
    recorded) and whose workflow is still a draft: every one, oldest first."""
    rows = core.conn.execute(
        "SELECT gi.* FROM gh_issues gi JOIN workflows w ON w.task_id = gi.task_id"
        " WHERE gi.intake = 'admitted' AND gi.task_id IS NOT NULL"
        " AND gi.reason IS NOT NULL AND w.status = 'draft'"
        " ORDER BY gi.first_seen_at, gi.rowid"
    )
    return [GhIssueRow.from_row(r) for r in rows]


def orphans(core: Core) -> list[str]:
    """Node ids of rows M4 admitted (a `task_sources` row) that were never
    linked: a crash between M4's transaction and `link_task_tx`."""
    rows = core.conn.execute(
        "SELECT gi.node_id FROM gh_issues gi JOIN task_sources ts"
        " ON ts.source = 'github_issue' AND ts.external_ref = gi.node_id"
        " WHERE gi.task_id IS NULL ORDER BY gi.first_seen_at, gi.rowid"
    )
    return [str(r[0]) for r in rows]


def waiting_operator_rows(core: Core, *, limit: int) -> list[GhIssueRow]:
    """Undelivered rows waiting for the operator (`needs_confirmation`),
    least recently refreshed first."""
    rows = core.conn.execute(
        "SELECT * FROM gh_issues WHERE task_id IS NULL"
        " AND intake = 'needs_confirmation' ORDER BY updated_at, rowid LIMIT ?",
        (limit,),
    )
    return [GhIssueRow.from_row(r) for r in rows]


def tracked_issues(core: Core, *, limit: int) -> list[GhIssueRow]:
    """Rows of open GitHub issue deliveries (workflow draft, active or
    waiting for the operator), oldest first: change detection re-reads them."""
    marks = ",".join("?" * len(OPEN_STATUSES))
    rows = core.conn.execute(
        "SELECT gi.* FROM gh_issues gi JOIN workflows w ON w.task_id = gi.task_id"
        f" WHERE w.status IN ({marks}) ORDER BY gi.first_seen_at, gi.rowid LIMIT ?",
        (*OPEN_STATUSES, limit),
    )
    return [GhIssueRow.from_row(r) for r in rows]


def task_for_issue(core: Core, node_id: str) -> str | None:
    """The task M4's admission wrote for this issue (`task_sources`), if any."""
    r = core.conn.execute(
        "SELECT task_id FROM task_sources WHERE source = 'github_issue'"
        " AND external_ref = ?",
        (node_id,),
    ).fetchone()
    return str(r[0]) if r else None


def admitted_via(core: Core, node_id: str) -> str | None:
    """The `via` of the issue's admission (its `gh_issue.admitted` event)."""
    r = core.conn.execute(
        "SELECT json_extract(data_json, '$.via') FROM events"
        " WHERE subject_type = 'gh_issue' AND subject_id = ?"
        " AND kind = 'gh_issue.admitted' ORDER BY id DESC LIMIT 1",
        (node_id,),
    ).fetchone()
    return r[0] if r and isinstance(r[0], str) else None


# --- writers (inside core.tx()) ------------------------------------------------


def _in_tx(core: Core) -> None:
    if not core.conn.in_transaction:
        raise AssertionError("github issue records writers need core.tx()")


def _get(core: Core, node_id: str) -> GhIssueRow:
    row = get_issue(core, node_id)
    if row is None:
        raise KeyError(node_id)
    return row


def _event(core: Core, row: GhIssueRow, kind: str, **data: Any) -> None:
    core._event("gh_issue", row.node_id, f"gh_issue.{kind}", issue=row.label, **data)


def upsert_issue_tx(
    core: Core,
    issue: GhIssue,
    *,
    repo: str,
    assigned_to_operator: bool,
    labelled: bool,
    now: str,
) -> GhIssueRow:
    """Insert a row (intake `new`, event `gh_issue.seen`) or refresh the
    GitHub-side columns of the existing one (no event: not a state)."""
    _in_tx(core)
    cols = (
        repo,
        issue.slug,
        issue.number,
        issue.url,
        issue_title(issue),
        issue.state,
        issue.state_reason,
        int(assigned_to_operator),
        int(labelled),
        issue.updated_at,
        now,
    )
    cur = core.conn.execute(
        "UPDATE gh_issues SET repo = ?, slug = ?, number = ?, url = ?, title = ?,"
        " state = ?, state_reason = ?, assigned_to_operator = ?, labelled = ?,"
        " gh_updated_at = ?, updated_at = ? WHERE node_id = ?",
        (*cols, issue.node_id),
    )
    if cur.rowcount == 0:
        core.conn.execute(
            "INSERT INTO gh_issues (repo, slug, number, url, title, state,"
            " state_reason, assigned_to_operator, labelled, gh_updated_at,"
            " updated_at, node_id, intake, first_seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)",
            (*cols, issue.node_id, now),
        )
        _event(core, _get(core, issue.node_id), "seen")
    return _get(core, issue.node_id)


def set_intake_tx(
    core: Core,
    node_id: str,
    intake: str,
    *,
    reason: str | None = None,
    fix: str | None = None,
) -> GhIssueRow:
    """The intake state with its reason and fix. A delivered row stays
    `admitted`. Event `gh_issue.intake` only when the state or the reason
    changed."""
    _in_tx(core)
    if intake not in INTAKE_STATES:
        raise ValueError(f"unknown intake state {intake!r}")
    old = _get(core, node_id)
    if old.task_id is not None and intake != "admitted":
        raise GhIssueConflict(f"{old.label} is delivered as task {old.task_id}")
    core.conn.execute(
        "UPDATE gh_issues SET intake = ?, reason = ?, fix = ?, updated_at = ?"
        " WHERE node_id = ?",
        (intake, reason, fix, core.now(), node_id),
    )
    if (old.intake, old.reason) != (intake, reason):
        _event(core, old, "intake", intake=intake, reason=reason)
    return _get(core, node_id)


def set_provenance_tx(
    core: Core,
    node_id: str,
    *,
    added_by_operator: bool | None,
    event_id: str | None,
    actor: str | None,
) -> None:
    """Who added the label, as last read (no event: a fact, not a state)."""
    _in_tx(core)
    core.conn.execute(
        "UPDATE gh_issues SET label_added_by_operator = ?, label_event_id = ?,"
        " label_actor = ? WHERE node_id = ?",
        (
            None if added_by_operator is None else int(added_by_operator),
            event_id,
            actor,
            node_id,
        ),
    )


def link_task_tx(
    core: Core,
    node_id: str,
    task_id: str,
    *,
    captured: dict | None,
    via: str,
    evidence: dict,
    reason: str | None,
) -> GhIssueRow:
    """The issue's delivery: `admitted` for good, with the change-detection
    baseline (`captured`: content parts plus `sha256`; None when an earlier
    admission was adopted, so the next refresh takes it). Compare-and-set: a
    row already linked is refused."""
    _in_tx(core)
    cur = core.conn.execute(
        "UPDATE gh_issues SET task_id = ?, intake = 'admitted', reason = ?,"
        " fix = NULL, captured_json = ?, content_sha256 = ?, updated_at = ?"
        " WHERE node_id = ? AND task_id IS NULL",
        (
            task_id,
            reason,
            None if captured is None else json.dumps(captured, sort_keys=True),
            None if captured is None else captured["sha256"],
            core.now(),
            node_id,
        ),
    )
    if cur.rowcount != 1:
        raise GhIssueConflict(f"issue {node_id} is already linked to a task")
    row = _get(core, node_id)
    _event(core, row, "admitted", task=task_id, via=via, evidence=evidence)
    return row


def set_captured_tx(core: Core, node_id: str, captured: dict) -> None:
    """The change-detection baseline of an adopted admission (no event)."""
    _in_tx(core)
    core.conn.execute(
        "UPDATE gh_issues SET captured_json = ?, content_sha256 = ?, updated_at = ?"
        " WHERE node_id = ? AND captured_json IS NULL",
        (json.dumps(captured, sort_keys=True), captured["sha256"], core.now(), node_id),
    )


def mark_changed_tx(
    core: Core, node_id: str, *, content_sha256: str, changes: list[str]
) -> None:
    """The issue's content differs from the captured brief: one
    `gh_issue.changed` event per new content hash (part names only)."""
    _in_tx(core)
    old = _get(core, node_id)
    if old.content_sha256 == content_sha256:
        return
    core.conn.execute(
        "UPDATE gh_issues SET content_sha256 = ?, changed_at = ?, changes_json = ?,"
        " updated_at = ? WHERE node_id = ?",
        (content_sha256, core.now(), json.dumps(changes), core.now(), node_id),
    )
    _event(core, old, "changed", changes=changes)


def mark_detached_tx(core: Core, node_id: str, detached: str | None) -> None:
    """Why the issue no longer matches its delivery (closed, unassigned,
    unlabelled, transferred), or None again; event `gh_issue.detached` when
    it changes."""
    _in_tx(core)
    old = _get(core, node_id)
    if old.detached == detached:
        return
    core.conn.execute(
        "UPDATE gh_issues SET detached = ?, updated_at = ? WHERE node_id = ?",
        (detached, core.now(), node_id),
    )
    _event(core, old, "detached", detached=detached)


def mark_checked_tx(core: Core, node_id: str) -> None:
    """A waiting row was re-checked and still matches: it goes to the back
    of `waiting_operator_rows` (no event)."""
    _in_tx(core)
    core.conn.execute(
        "UPDATE gh_issues SET updated_at = ? WHERE node_id = ?", (core.now(), node_id)
    )


def forget_unlinked_tx(core: Core, node_id: str) -> None:
    """Remove the row a refused manual pick wrote a moment before (never a
    linked row; the `gh_issue.seen` event stays as the record)."""
    _in_tx(core)
    core.conn.execute(
        "DELETE FROM gh_issues WHERE node_id = ? AND task_id IS NULL", (node_id,)
    )


def add_notified_tx(core: Core, node_id: str, key: str) -> bool:
    """Remember that the notice `key` was sent; False when it already was."""
    _in_tx(core)
    old = _get(core, node_id)
    if key in old.notified:
        return False
    core.conn.execute(
        "UPDATE gh_issues SET notified_json = ?, updated_at = ? WHERE node_id = ?",
        (json.dumps([*old.notified, key]), core.now(), node_id),
    )
    return True
