"""GitHub issue write-back: which comments a delivery's recorded rows call
for, and the comment text (P2b Task 4; modelled on `linear/writeback.py`).

`desired_ops` only reads (plain SELECTs). Its requests hold what Core knows:
the plan summary and criteria, the PR number and URL, draft, not_approved,
the PR's base, the task id. They hold neither the default branch (the API
knows it) nor rendered text: `render_comment` is a pure function the outbox
calls at send time, so a comment never says "closes when merged" about a
default branch that has since changed.

Agent text (plan summary, criteria) goes only through `body.fenced`, which
runs `body.neutralise` (closing words, `#N`, `@login` and github.com links
are broken), inside a code fence nothing can close.
"""

import re
from dataclasses import dataclass
from typing import Any, Literal

from switchboard.compose import records as compose_records  # 031 Task 13
from switchboard.config import GitHubIssuesSettings
from switchboard.core.service import Core, NotFound
from switchboard.workflow import body, records

Milestone = Literal["plan_approved", "pr_opened", "stopped"]

SUMMARY_CAP = 1000
CRITERION_CAP = 200
MAX_CRITERIA = 10
ELLIPSIS = "…"

# Core's own PR URL: https, nothing that could end a link or start syntax.
_PR_URL = re.compile(r"https://[^\s<>()\[\]`\"'\\]+")
_BRANCH_BAD = re.compile(r"[^A-Za-z0-9._/\-]")


@dataclass(frozen=True)
class OpSpec:
    kind: Literal["comment"]
    milestone: Milestone
    op_key: str
    request: dict


def op_key(node_id: str, milestone: str) -> str:
    return f"comment:{node_id}:{milestone}"


def marker(key: str) -> str:
    return f"<!-- switchboard:op {key} -->"


def is_own_marker_line(line: str, key: str) -> bool:
    """True only when `line` is exactly the op's marker. The outbox passes a
    comment body's last line (no stripping): `render_comment` puts the marker
    there and breaks any marker agent text carries."""
    return line == marker(key)


_ZWJ = "\u200d"
_COMMENT_OPEN = re.compile(r"<!")
_MARKER_WORD = re.compile(r"(?i)switchboard(\s*):(\s*)op")


def _unmarked(text: str) -> str:
    """Agent text that can never contain a valid marker: `<!` and
    `switchboard:op` are each broken with a zero-width joiner."""
    text = _COMMENT_OPEN.sub("<!" + _ZWJ, text)
    return _MARKER_WORD.sub(lambda m: f"switchboard{_ZWJ}{m[1]}:{m[2]}op", text)


# --- deriving --------------------------------------------------------------------


def _plan(core: Core, output_id: str) -> tuple[str, list[str]]:
    try:
        out = records.get_output(core, output_id).body
    except NotFound:
        out = None
    if not isinstance(out, dict):
        return "", []
    summary = out.get("summary_plain")
    crit = out.get("acceptance_criteria")
    return (
        summary if isinstance(summary, str) else "",
        [c for c in crit if isinstance(c, str)] if isinstance(crit, list) else [],
    )


def _pr(core: Core, wf_id: str) -> dict | None:
    ops = [
        op
        for op in records.ops_of(core, wf_id)
        if op.kind == "pr" and op.state == "succeeded" and isinstance(op.receipt, dict)
    ]
    # 031 Task 13 (R5): a composed task's PR is its finish(pr), not a pr op
    r = ops[-1].receipt if ops else compose_records.pr_receipt(core, wf_id)
    if r is None:
        return None
    # end 031 Task 13
    number, url = r.get("number"), r.get("url")
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or number <= 0
        or not isinstance(url, str)
        or _PR_URL.fullmatch(url) is None
    ):
        return None  # malformed receipt: fail closed
    base = r.get("base_ref")
    return {
        "pr_number": number,
        "pr_url": url,
        "draft": bool(r.get("draft")),
        "not_approved": bool(r.get("not_approved")),
        "base": base if isinstance(base, str) else None,
    }


def desired_ops(
    core: Core, task_id: str, settings: GitHubIssuesSettings
) -> list[OpSpec]:
    """The comments the recorded rows call for, in a fixed order with stable
    keys. Nothing without an issue row, with `write_back` off, before the plan
    is approved, or for a stop GitHub was never told started."""
    if not settings.write_back:
        return []
    row = core.conn.execute(
        "SELECT node_id FROM gh_issues WHERE task_id = ?", (task_id,)
    ).fetchone()
    wf = records.workflow_for_task(core, task_id)
    if row is None or wf is None:
        return []
    node_id = row["node_id"]
    ops: list[OpSpec] = []

    def add(milestone: Milestone, request: dict) -> None:
        ops.append(OpSpec("comment", milestone, op_key(node_id, milestone), request))

    if wf.approved_plan_id:
        summary, criteria = _plan(core, wf.approved_plan_id)
        add(
            "plan_approved",
            {"plan_summary": summary, "criteria": criteria, "task_id": task_id},
        )
    pr = _pr(core, wf.id)
    if pr is not None:
        add("pr_opened", {**pr, "task_id": task_id})
    if wf.status in ("cancelled", "manual"):
        # Only a plan comment that was or will be sent counts (not failed or
        # skipped), and a PR comment contradicts "stopped".
        told = core.conn.execute(
            "SELECT 1 FROM gh_issue_ops WHERE task_id = ? AND milestone ="
            " 'plan_approved' AND state IN"
            " ('pending', 'attempted', 'uncertain', 'succeeded')",
            (task_id,),
        ).fetchone()
        if told is not None and pr is None:
            add("stopped", {"task_id": task_id})
    return ops


# --- text ------------------------------------------------------------------------


def _branch(name: Any) -> str:
    if not isinstance(name, str) or not name:
        return "(unknown)"
    text = _BRANCH_BAD.sub("", name)[:100]
    return text or "(unknown)"


def _pr_line(
    *, pr_number: int, draft: bool, not_approved: bool, base: str | None, default: str
) -> str:
    if not_approved:
        return (
            f"Pull request opened as a draft: #{pr_number} (not approved by review); "
            "this issue will not close automatically."
        )
    if base != default:
        return (
            f"Pull request opened: #{pr_number}; it targets `{_branch(base)}`, "
            f"not the default branch `{_branch(default)}`, so this issue will "
            "not close automatically."
        )
    if draft:
        return (
            f"Pull request opened as a draft: #{pr_number}; "
            "this issue closes when it is merged and marked ready."
        )
    return f"Pull request opened: #{pr_number}; this issue closes when it is merged."


def render_comment(
    milestone: str,
    *,
    plan_summary: str | None = None,
    criteria: list[str] | None = None,
    pr_url: str | None = None,
    pr_number: int | None = None,
    draft: bool = False,
    not_approved: bool = False,
    base: str | None = None,
    default_branch: str,
    task_id: str,
    dashboard_url: str | None = None,
    op_key: str | None = None,
) -> str:
    """The comment for a milestone: first line `**Switchboard**`, the op's
    marker last (when `op_key` is given; the outbox always gives it)."""
    if milestone == "plan_approved":
        text = "**Switchboard** · plan approved, building now"
        summary = (
            body.fenced(_unmarked(plan_summary), SUMMARY_CAP)
            if plan_summary
            else ("(no summary recorded)")
        )
        text += f"\n\n{summary}"
        crit = criteria or []
        if crit:
            lines = [
                "- " + _unmarked(" ".join(c.split())[:CRITERION_CAP])
                for c in crit[:MAX_CRITERIA]
            ]
            if len(crit) > MAX_CRITERIA:
                lines.append(f"- {ELLIPSIS} and {len(crit) - MAX_CRITERIA} more")
            text += "\n\nAcceptance criteria:\n\n" + body.fenced(
                "\n".join(lines), MAX_CRITERIA * (CRITERION_CAP + 4) + 100
            )
    elif milestone == "pr_opened":
        if pr_number is None:
            raise ValueError("pr_opened needs a PR number")
        text = "**Switchboard** · " + _pr_line(
            pr_number=pr_number,
            draft=draft,
            not_approved=not_approved,
            base=base,
            default=default_branch,
        )
        if pr_url and _PR_URL.fullmatch(pr_url):
            text += f"\n\n{pr_url}"
    elif milestone == "stopped":
        text = "**Switchboard** · delivery stopped; no pull request will follow."
    else:
        raise ValueError(f"unknown milestone {milestone!r}")
    foot = f"\n\nTask `{task_id}`"
    if dashboard_url and _PR_URL.fullmatch(dashboard_url):
        foot += f" · {dashboard_url}"
    text += foot
    if op_key:
        text += f"\n\n{marker(op_key)}"
    return text
