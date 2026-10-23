"""`linear_issues` rows: readers and `*_tx` writers (M4L spec §1.3, §8).

Every writer runs inside the caller's `core.tx()` (they assert it) and writes
its event in the same transaction: subject `linear`, id = the issue UUID.
Events carry identifiers, intake states, reasons Switchboard wrote and part
names; never issue text (the browser stream shows every event's data).
Rows are never deleted; `task_id`, once set, never changes.

Op rows (`linear_ops`) belong to the outbox (Task 8); the only read of them
here is `own_comment_ids`.
"""

import json
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from switchboard.core.service import Core
from switchboard.linear.brief import issue_title
from switchboard.linear.models import IssueSummary

# The one Linear 409 class is the outbox's (Task 8); re-exported here and in
# linear.intake for the poller's own conflicts (not waiting for
# confirmation, no free slot, already delivered).
from switchboard.linear.outbox import LinearConflict

__all__ = ["LinearConflict", "LinearIssueRow", "LinearPickRefused"]

INTAKE_STATES = (
    "new",
    "unroutable",
    "waiting_slot",
    "needs_confirmation",
    "refused",
    "admitted",
    "closed",
)


class LinearPickRefused(Exception):
    """A manual pick or Start that cannot go ahead (a 4xx with reason and
    fix). Defined here so the API can import it without the poller."""

    def __init__(
        self, reason: str, fix: str, *, agent_reason: str | None = None
    ) -> None:
        super().__init__(f"{reason}; fix: {fix}")
        self.reason = reason
        self.fix = fix
        # M4L final fixes (4): what the orchestrator may read (Switchboard's
        # words only); `reason` itself is for the operator (plain text).
        self.agent_reason = agent_reason or reason


@dataclass(frozen=True)
class LinearIssueRow:
    issue_id: str
    identifier: str
    url: str
    title: str
    team_key: str
    project_id: str | None
    project_name: str | None
    state_type: str
    state_name: str
    assigned_to_me: bool
    labelled: bool
    label_added_by_me: bool | None
    repo: str | None
    intake: str
    reason: str | None
    fix: str | None
    task_id: str | None
    linear_updated_at: str
    captured: dict | None
    content_sha256: str | None
    changed_at: str | None
    changes: list[str]
    detached: str | None
    notified: list[str]
    first_seen_at: str
    updated_at: str

    @classmethod
    def from_row(cls, r: sqlite3.Row) -> "LinearIssueRow":
        mine = r["label_added_by_me"]
        return cls(
            issue_id=r["issue_id"],
            identifier=r["identifier"],
            url=r["url"],
            title=r["title"],
            team_key=r["team_key"],
            project_id=r["project_id"],
            project_name=r["project_name"],
            state_type=r["state_type"],
            state_name=r["state_name"],
            assigned_to_me=bool(r["assigned_to_me"]),
            labelled=bool(r["labelled"]),
            label_added_by_me=None if mine is None else bool(mine),
            repo=r["repo"],
            intake=r["intake"],
            reason=r["reason"],
            fix=r["fix"],
            task_id=r["task_id"],
            linear_updated_at=r["linear_updated_at"],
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


def get_issue(core: Core, issue_id: str) -> LinearIssueRow | None:
    r = core.conn.execute(
        "SELECT * FROM linear_issues WHERE issue_id = ?", (issue_id,)
    ).fetchone()
    return LinearIssueRow.from_row(r) if r else None


def issue_for_task(core: Core, task_id: str) -> LinearIssueRow | None:
    r = core.conn.execute(
        "SELECT * FROM linear_issues WHERE task_id = ?", (task_id,)
    ).fetchone()
    return LinearIssueRow.from_row(r) if r else None


def list_issues(
    core: Core, *, intake: Collection[str] | None = None, limit: int = 200
) -> list[LinearIssueRow]:
    """Oldest first (`first_seen_at`), optionally only some intake states."""
    if intake is not None:
        states = tuple(intake)
        if not states:
            return []
        marks = ",".join("?" * len(states))
        rows = core.conn.execute(
            f"SELECT * FROM linear_issues WHERE intake IN ({marks})"
            " ORDER BY first_seen_at, rowid LIMIT ?",
            (*states, limit),
        )
    else:
        rows = core.conn.execute(
            "SELECT * FROM linear_issues ORDER BY first_seen_at, rowid LIMIT ?",
            (limit,),
        )
    return [LinearIssueRow.from_row(r) for r in rows]


# M4L final fixes (2), (15)
def reconsider_rows(
    core: Core, *, limit: int, need_label: bool = True
) -> list[LinearIssueRow]:
    """Rows the poller re-considers: only ones that can auto-admit (no task,
    assigned and labelled, in SQL). `waiting_slot` first, oldest first, on
    their own `limit`; then up to `limit` of the others (`new`, `refused`,
    `unroutable`), so neither can crowd the waiting ones out. 041:
    `need_label` False (the poller takes assigned issues) drops the label."""
    can = "task_id IS NULL AND assigned_to_me = 1"
    if need_label:
        can += " AND labelled = 1"
    waiting = core.conn.execute(
        f"SELECT * FROM linear_issues WHERE {can} AND intake = 'waiting_slot'"
        " ORDER BY first_seen_at, rowid LIMIT ?",
        (limit,),
    ).fetchall()
    others = core.conn.execute(
        f"SELECT * FROM linear_issues WHERE {can}"
        " AND intake IN ('new', 'refused', 'unroutable')"
        " ORDER BY first_seen_at, rowid LIMIT ?",
        (limit,),
    ).fetchall()
    return [LinearIssueRow.from_row(r) for r in (*waiting, *others)]


def waiting_operator_rows(core: Core, *, limit: int = 50) -> list[LinearIssueRow]:
    """Undelivered rows shown to the operator (`needs_confirmation`,
    `unroutable`), least recently refreshed first, so a poll re-reads up to
    `limit` of them (one tracked query) and the rest on later polls."""
    rows = core.conn.execute(
        "SELECT * FROM linear_issues WHERE task_id IS NULL"
        " AND intake IN ('needs_confirmation', 'unroutable')"
        " ORDER BY updated_at, rowid LIMIT ?",
        (limit,),
    )
    return [LinearIssueRow.from_row(r) for r in rows]


# end M4L final fixes (2), (15)


def tracked_issues(core: Core, *, limit: int = 50) -> list[LinearIssueRow]:
    """Rows of open Linear deliveries (workflow draft, active or waiting for
    the operator), oldest first: the issues change detection re-reads."""
    rows = core.conn.execute(
        "SELECT li.* FROM linear_issues li JOIN workflows w ON w.task_id = li.task_id"
        " WHERE w.status IN ('draft', 'active', 'waiting_operator')"
        " ORDER BY li.first_seen_at, li.rowid LIMIT ?",
        (limit,),
    )
    return [LinearIssueRow.from_row(r) for r in rows]


def own_comment_ids(core: Core, issue_id: str) -> set[str]:
    """Every comment id Switchboard's outbox chose for this issue, whatever
    the op's state: a comment that may exist is ours, never brief text."""
    rows = core.conn.execute(
        "SELECT json_extract(request_json, '$.comment_id') FROM linear_ops"
        " WHERE issue_id = ? AND kind = 'comment'",
        (issue_id,),
    )
    return {r[0] for r in rows if isinstance(r[0], str)}


def task_for_issue(core: Core, issue_id: str) -> str | None:
    """The task M4's admission wrote for this issue (`task_sources`), if any."""
    r = core.conn.execute(
        "SELECT task_id FROM task_sources WHERE source = 'linear' AND external_ref = ?",
        (issue_id,),
    ).fetchone()
    return str(r[0]) if r else None


def admitted_via(core: Core, issue_id: str) -> str | None:
    """The `via` of the issue's admission (its `linear.admitted` event)."""
    r = core.conn.execute(
        "SELECT json_extract(data_json, '$.via') FROM events"
        " WHERE subject_type = 'linear' AND subject_id = ? AND kind = 'linear.admitted'"
        " ORDER BY id DESC LIMIT 1",
        (issue_id,),
    ).fetchone()
    return r[0] if r and isinstance(r[0], str) else None


def row_summary(row: LinearIssueRow) -> IssueSummary:
    """The stored Linear-side fields as an IssueSummary, enough to route and
    to decide whether to fetch (ids Switchboard does not store are "")."""
    return IssueSummary(
        id=row.issue_id,
        identifier=row.identifier,
        title=row.title,
        url=row.url,
        updated_at=row.linear_updated_at,
        state_id="",
        state_name=row.state_name,
        state_type=row.state_type,
        team_id="",
        team_key=row.team_key,
        project_id=row.project_id,
        project_name=row.project_name,
        assignee_id=None,
        labels=(),
    )


# --- writers (inside core.tx()) ------------------------------------------------


def _in_tx(core: Core) -> None:
    if not core.conn.in_transaction:
        raise AssertionError("linear records writers need core.tx()")


def _get(core: Core, issue_id: str) -> LinearIssueRow:
    row = get_issue(core, issue_id)
    if row is None:
        raise KeyError(issue_id)
    return row


def _event(core: Core, issue_id: str, kind: str, **data: Any) -> None:
    core._event("linear", issue_id, kind, **data)


def upsert_issue_tx(
    core: Core, s: IssueSummary, *, assigned_to_me: bool, labelled: bool, now: str
) -> LinearIssueRow:
    """Insert a row (intake `new`, event `linear.seen`) or refresh the
    Linear-side columns of the existing one (no event: not a state)."""
    _in_tx(core)
    cols = (
        s.identifier,
        s.url,
        issue_title(s),
        s.team_key,
        s.project_id,
        s.project_name,
        s.state_type,
        s.state_name,
        int(assigned_to_me),
        int(labelled),
        s.updated_at,
        now,
    )
    cur = core.conn.execute(
        "UPDATE linear_issues SET identifier = ?, url = ?, title = ?, team_key = ?,"
        " project_id = ?, project_name = ?, state_type = ?, state_name = ?,"
        " assigned_to_me = ?, labelled = ?, linear_updated_at = ?, updated_at = ?"
        " WHERE issue_id = ?",
        (*cols, s.id),
    )
    if cur.rowcount == 0:
        core.conn.execute(
            "INSERT INTO linear_issues (identifier, url, title, team_key, project_id,"
            " project_name, state_type, state_name, assigned_to_me, labelled,"
            " linear_updated_at, updated_at, issue_id, intake, first_seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'new', ?)",
            (*cols, s.id, now),
        )
        _event(core, s.id, "linear.seen", identifier=s.identifier)
    return _get(core, s.id)


def set_intake_tx(
    core: Core,
    issue_id: str,
    intake: str,
    *,
    repo: str | None = None,
    reason: str | None = None,
    fix: str | None = None,
) -> LinearIssueRow:
    """The intake state with its reason and fix (`repo` is the routed alias,
    None when unroutable). Event `linear.intake` only when the state or the
    reason changed."""
    _in_tx(core)
    if intake not in INTAKE_STATES:
        raise ValueError(f"unknown intake state {intake!r}")
    old = _get(core, issue_id)
    core.conn.execute(
        "UPDATE linear_issues SET intake = ?, repo = ?, reason = ?, fix = ?,"
        " updated_at = ? WHERE issue_id = ?",
        (intake, repo, reason, fix, core.now(), issue_id),
    )
    if (old.intake, old.reason) != (intake, reason):
        _event(core, issue_id, "linear.intake", intake=intake, reason=reason)
    return _get(core, issue_id)


def link_task_tx(
    core: Core,
    issue_id: str,
    task_id: str,
    *,
    repo: str,
    captured: dict | None,
    label_added_by_me: bool | None,
    via: str,
    evidence: dict,
    reason: str | None,
) -> LinearIssueRow:
    """The issue's delivery: `admitted` for good, with what was captured
    (`content_parts` at admission; None when an earlier admission was
    adopted, so the next refresh takes the baseline). Compare-and-set: a
    row already linked is refused."""
    _in_tx(core)
    cur = core.conn.execute(
        "UPDATE linear_issues SET task_id = ?, repo = ?, intake = 'admitted',"
        " reason = ?, fix = NULL, captured_json = ?, content_sha256 = ?,"
        " label_added_by_me = ?, updated_at = ? WHERE issue_id = ? AND task_id IS NULL",
        (
            task_id,
            repo,
            reason,
            None if captured is None else json.dumps(captured, sort_keys=True),
            None if captured is None else captured["sha256"],
            None if label_added_by_me is None else int(label_added_by_me),
            core.now(),
            issue_id,
        ),
    )
    if cur.rowcount != 1:
        raise LinearConflict(f"issue {issue_id} is already linked to a task")
    _event(core, issue_id, "linear.admitted", task=task_id, via=via, evidence=evidence)
    return _get(core, issue_id)


def set_captured_tx(core: Core, issue_id: str, captured: dict) -> None:
    """The change-detection baseline of an adopted admission (no event)."""
    _in_tx(core)
    core.conn.execute(
        "UPDATE linear_issues SET captured_json = ?, content_sha256 = ?,"
        " updated_at = ? WHERE issue_id = ? AND captured_json IS NULL",
        (
            json.dumps(captured, sort_keys=True),
            captured["sha256"],
            core.now(),
            issue_id,
        ),
    )


def mark_changed_tx(
    core: Core, issue_id: str, *, content_sha256: str, changes: list[str]
) -> None:
    """The issue's content differs from the captured brief (spec §4.5): one
    `linear.issue_changed` event per new content hash (part names only)."""
    _in_tx(core)
    old = _get(core, issue_id)
    if old.content_sha256 == content_sha256:
        return
    core.conn.execute(
        "UPDATE linear_issues SET content_sha256 = ?, changed_at = ?,"
        " changes_json = ?, updated_at = ? WHERE issue_id = ?",
        (content_sha256, core.now(), json.dumps(changes), core.now(), issue_id),
    )
    _event(core, issue_id, "linear.issue_changed", changes=changes)


def mark_detached_tx(core: Core, issue_id: str, detached: str | None) -> None:
    """Why the issue no longer matches (U20), or None again; event
    `linear.detached` when it changes."""
    _in_tx(core)
    old = _get(core, issue_id)
    if old.detached == detached:
        return
    core.conn.execute(
        "UPDATE linear_issues SET detached = ?, updated_at = ? WHERE issue_id = ?",
        (detached, core.now(), issue_id),
    )
    _event(core, issue_id, "linear.detached", detached=detached)


def add_notified_tx(core: Core, issue_id: str, key: str) -> bool:
    """Remember that the notice `key` was sent; False when it already was."""
    _in_tx(core)
    old = _get(core, issue_id)
    if key in old.notified:
        return False
    core.conn.execute(
        "UPDATE linear_issues SET notified_json = ?, updated_at = ? WHERE issue_id = ?",
        (json.dumps([*old.notified, key]), core.now(), issue_id),
    )
    return True
