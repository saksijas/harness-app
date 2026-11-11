"""What the operator actually did (033, spec §2): derived at read time from
rows Switchboard already keeps, as `evals/outcomes.py` is. No table.

A `Signal` cites the durable row it came from (`ref`): a finding, a task or a
question. A started proposal's PR outcome is joined by its link (the
finding's `task_id`, the PR watch's and the review conversation's
`task_id`), never by time. `trusted` is the Rule of Two's: the operator's own
action or words (True), or text an agent or a PR wrote (False).

Ways it could fail, written down before the code:
1. a PR outcome is attributed to the wrong finding (joined by time);
2. a picked option (an agent's words) is read as the operator's;
3. an answer by the orchestrator, the eval operator or an agent is read as
   the operator's;
4. a stack with one PR closed reads as merged; an open PR reads as decided;
5. a digest skip is counted before the week after the digest has passed,
   or twice for one proposal;
6. a follow-up fix is read from a merge whose diff is empty (fast-forward)
   or a git failure, instead of being skipped.
"""

import asyncio
import json
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from switchboard.core.store import iso
from switchboard.improve import store

DECISIONS = ("started", "dismissed", "skipped")
PR_OUTCOMES = ("merged_clean", "merged_changed", "closed")
WORDS = ("plan_comment", "ask_answer")
OPERATOR_BY = ("user", "operator")  # compose/approval.OPERATOR_ANSWERED_BY
SKIP_AFTER = timedelta(days=7)
FIX_WINDOW = timedelta(days=14)
AUTO_EVENT = "improve.auto_started"  # the audit event and attention kind
OTHER = "other"


@dataclass(frozen=True)
class Signal:
    kind: str  # DECISIONS | PR_OUTCOMES | WORDS | follow_up_fix
    category: str  # the proposal kind, or "other"
    at: str  # ISO time
    ref: dict[str, str]  # {"kind": finding|task|question, "ref": id}
    trusted: bool
    text: str | None = None
    finding_id: str | None = None
    task_id: str | None = None
    auto: bool = False  # the proposal was started by Core (rung 4)


def _json(text: str | None) -> Any:
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def auto_started(conn: sqlite3.Connection, finding_id: str) -> bool:
    """The finding's task was started by Core (rung 4): `tasks.started_by`,
    written with the admission, so a crash cannot leave it unsaid."""
    row = conn.execute(
        "SELECT t.started_by FROM improve_findings f JOIN tasks t"
        " ON t.id = f.task_id WHERE f.id = ?",
        (finding_id,),
    ).fetchone()
    return row is not None and row["started_by"] == "core"


def proposal_signals(conn: sqlite3.Connection) -> list[Signal]:
    """A rated proposal started (`started`, `done`) or dismissed."""
    out = []
    for r in store.proposals(conn):
        kind = {"started": "started", "done": "started", "dismissed": "dismissed"}
        if r["state"] not in kind:
            continue
        out.append(
            Signal(
                kind=kind[r["state"]],
                category=r["kind"],
                at=r["updated_at"],
                ref={"kind": "finding", "ref": r["id"]},
                trusted=True,
                finding_id=r["id"],
                task_id=r["task_id"],
                auto=auto_started(conn, r["id"]),
            )
        )
    return out


def digests(conn: sqlite3.Connection) -> list[str]:
    """When each Friday Upgrade digest was sent (its kv row), oldest first."""
    from switchboard.improve.proposals import UPGRADE_KEY

    rows = conn.execute(
        "SELECT updated_at FROM kv WHERE key LIKE ? ORDER BY updated_at",
        (UPGRADE_KEY + "%",),
    )
    return [r["updated_at"] for r in rows]


def digest_skips(conn: sqlite3.Connection, now: datetime) -> list[Signal]:
    """A proposal a digest listed (created before it) and still `new` a week
    after it: skipped once, at the first such digest."""
    sent = digests(conn)
    out = []
    for r in store.proposals(conn, state="new"):
        at = next((d for d in sent if r["created_at"] <= d), None)
        if at is None:
            continue
        when = datetime.fromisoformat(at) + SKIP_AFTER
        if when > now:
            continue
        out.append(
            Signal(
                kind="skipped",
                category=r["kind"],
                at=iso(when),
                ref={"kind": "finding", "ref": r["id"]},
                trusted=True,
                finding_id=r["id"],
            )
        )
    return out


def task_outcome(conn: sqlite3.Connection, task_id: str) -> tuple[str, str] | None:
    """(outcome, at) of a composed task's PR: `closed` (cancelled, or any of
    its PRs closed unmerged), `merged_clean` (every PR merged, one review
    round at most), `merged_changed` (more rounds), None while undecided."""
    c = conn.execute(
        "SELECT finished_outcome, updated_at FROM composed_tasks WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    if c is None:
        return None
    if c["finished_outcome"] == "cancelled":
        return "closed", c["updated_at"]
    watches = conn.execute(
        "SELECT pr_state, updated_at FROM pr_watches WHERE task_id = ?", (task_id,)
    ).fetchall()
    states = {w["pr_state"] for w in watches}
    at = max((w["updated_at"] for w in watches), default=c["updated_at"])
    if "CLOSED" in states:
        return "closed", at
    if not watches or states != {"MERGED"}:
        return None
    rounds = conn.execute(
        "SELECT COALESCE(MAX(rounds), 0) FROM review_conversations WHERE task_id = ?",
        (task_id,),
    ).fetchone()[0]
    return ("merged_changed" if int(rounds) > 1 else "merged_clean"), at


def _finding_of(conn: sqlite3.Connection) -> dict[str, sqlite3.Row]:
    return {
        r["task_id"]: r
        for r in conn.execute(
            "SELECT id, kind, task_id FROM improve_findings WHERE task_id IS NOT NULL"
        )
    }


def pr_outcomes(conn: sqlite3.Connection) -> list[Signal]:
    """Each composed task's decided PR outcome, under its finding's kind (a
    task no finding started is `other`)."""
    findings = _finding_of(conn)
    out = []
    for r in conn.execute("SELECT task_id FROM composed_tasks ORDER BY rowid"):
        got = task_outcome(conn, r["task_id"])
        if got is None:
            continue
        f = findings.get(r["task_id"])
        out.append(
            Signal(
                kind=got[0],
                category=f["kind"] if f is not None else OTHER,
                at=got[1],
                ref={"kind": "task", "ref": r["task_id"]},
                trusted=True,
                finding_id=f["id"] if f is not None else None,
                task_id=r["task_id"],
                auto=f is not None and auto_started(conn, f["id"]),
            )
        )
    return out


def operator_words(conn: sqlite3.Connection) -> list[Signal]:
    """The operator's plan comments and escalation answers on composed tasks.
    A typed text is theirs (trusted); a picked option was written by an
    agent (untrusted). Answers by anyone else are not read."""
    rows = conn.execute(
        "SELECT q.id, q.body_json, q.answer_json, q.answered_at, c.task_id"
        " FROM workflow_questions q JOIN composed_tasks c"
        " ON c.workflow_id = q.workflow_id"
        " WHERE q.status = 'answered' AND q.answered_by IN (?, ?)"
        " ORDER BY q.answered_at, q.rowid",
        OPERATOR_BY,
    )
    findings = _finding_of(conn)
    out = []
    for r in rows:
        body, answer = _json(r["body_json"]) or {}, _json(r["answer_json"]) or {}
        compose, action = body.get("compose"), answer.get("action")
        if compose == "plan" and action == "comment":
            kind, text, trusted = "plan_comment", answer.get("text"), True
        elif compose == "ask" and action == "answer" and "text" in answer:
            kind, text, trusted = "ask_answer", answer.get("text"), True
        elif compose == "ask" and action == "answer" and "choice" in answer:
            kind, text, trusted = "ask_answer", answer.get("choice"), False
        else:
            continue
        if not isinstance(text, str) or not text.strip():
            continue
        f = findings.get(r["task_id"])
        out.append(
            Signal(
                kind=kind,
                category=f["kind"] if f is not None else OTHER,
                at=r["answered_at"] or "",
                ref={"kind": "question", "ref": r["id"]},
                trusted=trusted,
                text=" ".join(text.split()),
                task_id=r["task_id"],
            )
        )
    return out


def collect(conn: sqlite3.Connection, now: datetime) -> list[Signal]:
    """Every signal but the follow-up fixes (which read git), oldest first."""
    got = [
        *proposal_signals(conn),
        *digest_skips(conn, now),
        *pr_outcomes(conn),
        *operator_words(conn),
    ]
    return sorted(got, key=lambda s: s.at)


# --- Follow-up fixes (spec §2.1) ---------------------------------------------


@dataclass(frozen=True)
class MergedPr:
    task_id: str
    at: str
    files: frozenset[str]


def fix_files(
    prs: list[MergedPr], window: timedelta = FIX_WINDOW
) -> dict[str, list[str]]:
    """For each file, the tasks whose merged PR touched it within `window`
    after an earlier merged PR touched it (the follow-up fixes), oldest
    first."""
    ordered = sorted(prs, key=lambda p: p.at)
    out: dict[str, list[str]] = {}
    for i, later in enumerate(ordered):
        t = datetime.fromisoformat(later.at)
        for earlier in ordered[:i]:
            if earlier.task_id == later.task_id:
                continue
            if t - datetime.fromisoformat(earlier.at) > window:
                continue
            for path in sorted(earlier.files & later.files):
                fixes = out.setdefault(path, [])
                if later.task_id not in fixes:
                    fixes.append(later.task_id)
    return out


Changed = Callable[[Path, str, str], Awaitable[set[str] | None]]


async def _merge_base(repo: Path, a: str, b: str) -> str | None:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            "-C",
            str(repo),
            "merge-base",
            a,
            b,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=20)
    except (OSError, TimeoutError):
        return None
    if proc.returncode != 0:
        return None
    return out.decode().strip() or None


async def merged_prs(
    conn: sqlite3.Connection,
    repo_path: Callable[[str], Path | None],
    since: datetime,
    *,
    changed: Changed | None = None,
    merge_base: Callable[[Path, str, str], Awaitable[str | None]] = _merge_base,
) -> list[MergedPr]:
    """Merged PRs of composed tasks since `since`, each with its files: the
    diff from the merge-base of its head and `origin/<base>` to its head
    (review_gh.learn.git_changed). A head already in its base (a merge
    commit or a fast-forward) or a git failure is skipped (033a)."""
    if changed is None:
        from switchboard.review_gh.learn import git_changed as changed
    rows = conn.execute(
        "SELECT task_id, head_sha, base_ref, updated_at FROM pr_watches"
        " WHERE pr_state = 'MERGED' AND task_id IS NOT NULL AND head_sha IS NOT NULL"
        " AND base_ref IS NOT NULL AND updated_at >= ? ORDER BY updated_at",
        (iso(since),),
    ).fetchall()
    out = []
    for r in rows:
        repo = repo_path(r["task_id"])
        if repo is None:
            continue
        base = await merge_base(repo, f"origin/{r['base_ref']}", r["head_sha"])
        if base is None or base == r["head_sha"]:
            continue
        files = await changed(repo, base, r["head_sha"])
        if files:
            out.append(MergedPr(r["task_id"], r["updated_at"], frozenset(files)))
    return out
