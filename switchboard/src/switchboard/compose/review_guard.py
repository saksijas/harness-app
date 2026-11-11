"""069: the review loop guard (spec 2026-11-10-069-review-loop-guard-design).

On a re-review, Core judges each finding of a composed review agent's
verdict against `git diff -U0 -M F1 H` (F1: the task's first reviewed head,
H: this verdict's) and declines a late one on code unchanged since F1, with
a reason (`judge`, D5). Never declined: a Critical, the PROTECTED classes,
a finding with no path, a repeat of an earlier kept finding, one on or near
a changed line, one naming a changed name.

The state is events on the composed task: REVIEWED (every judged verdict:
its head and kept findings; the oldest one's head is F1), DECLINED (one per
decline) and REOPENED (the operator's Reopen, `reopen`). Behind
`review.loop_guard` (off: nothing here runs).
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

from switchboard.compose import notebook

log = logging.getLogger(__name__)

VERSION = "069.1"
REVIEWED = "review_guard.reviewed"
DECLINED = "review_guard.declined"
REOPENED = "review_guard.reopened"
WAKE_KIND = "compose.review_reopened"
WINDOW = 10  # lines around a changed range that count as changed code
REPEAT_WORDS = 0.5
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
# Security or authorization, data loss or migration, money/pricing/sizing, a
# failing test/build/typecheck: never declined (D5.1). Matched on the lower-
# cased text, plain words and path.
PROTECTED = re.compile(
    r"secur|auth|permission|privilege|secret|token|credential|password|inject"
    r"|xss|csrf|sandbox|escap|sanitiz|crypt|leak"
    r"|data loss|lose|lost|delet|drop|truncat|corrupt|overwrit|migrat|schema"
    r"|rollback|backfill"
    r"|money|price|pricing|bill|cost|charge|payment|invoice|refund|currenc"
    r"|sizing|budget|quota|spend"
    r"|fail|broken|break|crash|exception|traceback|typecheck|type error"
    r"|build|compile"
)
_TICKS = re.compile(r"`([^`]{1,80})`")
_CODE = re.compile(
    r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b"  # a.b
    r"|\b\w*_\w+\b"  # a_b
    r"|\b\w+(?=\(\))"  # a()
    r"|\b[a-z]+[A-Z]\w*\b"  # camelCase
)
_WORD = re.compile(r"[a-z0-9]{3,}")


def on(config: Any) -> bool:
    return bool(config.settings.review.loop_guard)


# --- the diff and the judgement (pure) ----------------------------------------


@dataclass(frozen=True)
class Diff:
    """`git diff -U0 -M`: each file's changed ranges on H's side (under its
    new and its old path), and the text of every changed line."""

    ranges: dict[str, list[tuple[int, int]]]
    changed: str


def _path(raw: str) -> str | None:
    raw = raw.strip().strip('"')
    if raw == "/dev/null":
        return None
    return raw[2:] if raw[:2] in ("a/", "b/") else raw


def parse_diff(out: str) -> Diff:
    ranges: dict[str, list[tuple[int, int]]] = {}
    changed: list[str] = []
    names: list[str] = []
    hunk = False  # past the file's header: a "--- " line is a removed line
    for line in out.splitlines():
        if line.startswith("diff --git "):
            names, hunk = [], False
        elif not hunk and line.startswith(("--- ", "+++ ")):
            if (p := _path(line[4:])) is not None and p not in names:
                names.append(p)
                ranges.setdefault(p, [])
        elif not hunk and line.startswith(("rename from ", "rename to ")):
            if (p := line.split(" ", 2)[2]) not in names:
                names.append(p)
                ranges.setdefault(p, [])
        elif m := _HUNK.match(line):
            hunk = True
            start, count = int(m[1]), int(m[2] if m[2] is not None else 1)
            for p in names:
                ranges[p].append((start, start + max(count, 1) - 1))
        elif hunk and line[:1] in ("+", "-"):
            changed.append(line[1:])
    return Diff(ranges, "\n".join(changed))


def _names(text: str) -> set[str]:
    out = {w for span in _TICKS.findall(text) for w in re.findall(r"\w{2,}", span)}
    for m in _CODE.findall(text):
        out.update(part for part in m.split(".") if len(part) >= 2)
    return out


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def _repeat(f: dict[str, Any], earlier: list[dict[str, Any]]) -> bool:
    mine = _words(str(f.get("text") or ""))
    for e in earlier:
        if e.get("path") != f.get("path"):
            continue
        if f.get("line") and e.get("line") == f.get("line"):
            return True
        theirs = _words(str(e.get("text") or ""))
        if mine and theirs and len(mine & theirs) / len(mine | theirs) >= REPEAT_WORDS:
            return True
    return False


def verdict(f: dict[str, Any], diff: Diff, earlier: list[dict[str, Any]]) -> str:
    """D5: why `f` is kept (`blocking`, `protected`, `no path`, `repeat`,
    `changed`, `caller`), or `declined`."""
    path = f.get("path")
    said = f"{f.get('text') or ''} {f.get('plain') or ''}"
    if f.get("severity") == "Critical":
        return "blocking"
    if PROTECTED.search(f"{said} {path or ''}".lower()):
        return "protected"
    if not path:
        return "no path"
    if _repeat(f, earlier):
        return "repeat"
    if path in diff.ranges:
        line = f.get("line")
        if not line or any(
            a - WINDOW <= int(line) <= b + WINDOW for a, b in diff.ranges[path]
        ):
            return "changed"
    for name in _names(said):
        if re.search(rf"(?<!\w){re.escape(name)}(?!\w)", diff.changed):
            return "caller"
    return "declined"


# --- a verdict (D2-D6) ----------------------------------------------------------


@dataclass(frozen=True)
class Judged:
    head: str | None
    f1: str | None
    kept: list[dict[str, Any]]
    declined: list[dict[str, Any]] = field(default_factory=list)
    problem: str | None = None  # a Core line when the diff could not be read

    def reason(self) -> str:
        return f"unchanged since your first review at {(self.f1 or '')[:7]}"

    def note(self) -> str:
        return (
            f"Core declined {len(self.declined)} finding(s) on code unchanged since"
            f" {(self.f1 or '')[:7]} (loop guard): the task card lists them."
        )


def _bare(f: dict[str, Any]) -> dict[str, Any]:
    return {k: f.get(k) for k in ("severity", "path", "line", "text")}


def _reviewed(core: Any, task_id: str) -> list[dict[str, Any]]:
    rows = core.conn.execute(
        "SELECT data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = ? ORDER BY id",
        (task_id, REVIEWED),
    ).fetchall()
    return [json.loads(r["data_json"]) for r in rows]


def _read_diff(repo: Any, f1: str, head: str) -> str:
    from switchboard.workflow import gitops

    return gitops.diff_u0(repo, f1, head)


async def judge(
    manager: Any, core: Any, agent: Any, findings: list[dict[str, Any]]
) -> Judged | None:
    """The guard on a review agent's verdict about to be recorded; None with
    the guard off or for another agent. Keeps every finding when this is no
    re-review or the diff cannot be read. Never raises."""
    config = manager.config
    if not on(config) or agent.capability != "review":
        return None
    findings = list(findings)
    try:
        from switchboard.review_gh import flow as review_flow

        head = review_flow.reviewed_head(core, config, agent)
        rounds = _reviewed(core, agent.task_id)
        heads = [r["head"] for r in rounds if _HEX40.fullmatch(str(r.get("head")))]
        f1 = heads[0] if heads else None
        if not (f1 and head and _HEX40.fullmatch(f1) and _HEX40.fullmatch(head)):
            return Judged(head, f1, findings)
        if f1 == head or not findings:
            return Judged(head, f1, findings)
        repo = config.repo(core.get_task(agent.task_id).repo)
        try:
            diff = parse_diff(await asyncio.to_thread(_read_diff, repo, f1, head))
        except Exception:
            log.warning("loop guard of %s read no diff", agent.agent_id)
            return Judged(head, f1, findings, problem=(
                f"{agent.agent_id} loop guard: no diff {f1[:7]}..{head[:7]},"
                " nothing declined"
            ))  # fmt: skip
        earlier = [k for r in rounds for k in r.get("kept") or []]
        kept, declined = [], []
        for f in findings:
            (declined if verdict(f, diff, earlier) == "declined" else kept).append(f)
        return Judged(head, f1, kept, declined)
    except Exception:
        log.exception("the loop guard of %s failed", agent.agent_id)
        return Judged(None, None, findings)


def record_tx(core: Any, agent: Any, judged: Judged) -> None:
    """D6, inside the verdict's own transaction: REVIEWED, one DECLINED per
    decline, and Core's line."""
    task_id = agent.task_id
    core._event(
        "task", task_id, REVIEWED, version=VERSION, agent_id=agent.agent_id,
        head=judged.head, f1=judged.f1, kept=[_bare(f) for f in judged.kept],
    )  # fmt: skip
    if judged.problem:
        notebook.core_line_tx(core, task_id, judged.problem)
    if not judged.declined:
        return
    (n,) = core.conn.execute(
        "SELECT COUNT(*) FROM events WHERE subject_type = 'task' AND subject_id = ?"
        " AND kind = ?",
        (task_id, DECLINED),
    ).fetchone()
    for k, f in enumerate(judged.declined, n + 1):
        core._event(
            "task", task_id, DECLINED, version=VERSION,
            decline_id=f"{agent.agent_id}.{k}", agent_id=agent.agent_id,
            f1=judged.f1, head=judged.head, finding=_bare(f), reason=judged.reason(),
        )  # fmt: skip
    total = len(judged.kept) + len(judged.declined)
    notebook.core_line_tx(
        core, task_id,
        f"{agent.agent_id} loop guard: declined {len(judged.declined)} of {total}"
        f" finding(s) on code unchanged since {(judged.f1 or '')[:7]}",
    )  # fmt: skip


def summary(text: Any, judged: Judged) -> str:
    """The summary of a verdict with declines (D6)."""
    from switchboard.compose import review_pipeline

    return f"{review_pipeline.summary_of(text, judged.kept)}\n\n{judged.note()}"


# --- the card and Reopen (D7, D8) ---------------------------------------------------


def where(f: dict[str, Any]) -> str:
    path = str(f.get("path") or "")
    return f"{path}:{f['line']}" if path and f.get("line") else path


def declines(
    core: Any, task_id: str, *, open_only: bool = True
) -> list[dict[str, Any]]:
    """The task's DECLINED events, oldest first; without the reopened ones."""
    rows = core.conn.execute(
        "SELECT kind, data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind IN (?, ?) ORDER BY id",
        (task_id, DECLINED, REOPENED),
    ).fetchall()
    found, reopened = [], set()
    for r in rows:
        data = json.loads(r["data_json"])
        if r["kind"] == REOPENED:
            reopened.add(data.get("decline_id"))
        else:
            found.append(data)
    return [d for d in found if not (open_only and d["decline_id"] in reopened)]


class Reopened(Exception):
    """The decline is already reopened."""


def reopen(core: Any, waker: Any, task_id: str, decline_id: str) -> str:
    """D8: REOPENED and the finding as the reviewer's summary (one
    transaction), then Core's wake line; the line. LookupError (no such
    decline) or Reopened, with nothing written."""
    with core.tx():
        got = [d for d in declines(core, task_id, open_only=False)
               if d.get("decline_id") == decline_id]  # fmt: skip
        if not got:
            raise LookupError(decline_id)
        if not any(d["decline_id"] == decline_id for d in declines(core, task_id)):
            raise Reopened(decline_id)
        d = got[0]
        core._event("task", task_id, REOPENED, decline_id=decline_id,
                    agent_id=d["agent_id"])  # fmt: skip
        notebook.summary_tx(
            core, task_id, d["agent_id"], str(d["finding"].get("text") or "")
        )
    f = d["finding"]
    at = where(f)
    line = (
        f"The operator reopened {d['agent_id']}'s declined review finding"
        f" {decline_id} ({f.get('severity')}{f' · {at}' if at else ''}):"
        " pass it to the builder"
    )
    if waker is not None:
        waker.invariant(task_id, WAKE_KIND, line)
    else:
        with core.tx():
            notebook.core_line_tx(core, task_id, line)
    return line
