"""Linear write-back: which operations a delivery's recorded rows call for,
and the text Core writes (M4L spec §6.1, §6.3, §6.4; plan Task 5).

`facts` is the only reader (plain SELECTs on the loop thread, never a write);
`desired_ops`, `render_comment`, `neutralise` and `forward_target_ok` are pure.
Task 8's outbox journals what `desired_ops` returns (`INSERT ... ON
CONFLICT(op_key) DO NOTHING`), so an op's request is fixed by its first
derivation.

Comments are posted as the operator (a personal key) into a workspace other
people read, so only Switchboard's own lines render as Markdown. Agent text
(the plan summary and criteria, written by a worker that read the
attacker-writable issue) goes inside a fenced code block it cannot close
(every backtick is replaced), with control characters dropped and each field
capped: the M4 security review's rule for PR bodies (`workflow/body.py`).
Core's lines carry only the task id, the dashboard task URL (spec §6.4) and
the PR URL from M4's receipt (checked: https, no whitespace or Markdown
punctuation). No path, branch, SHA, run id or token is ever read here.
"""

import hashlib
import hmac
import html
import json  # M4S final fix A
import re
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from switchboard.compose import records as compose_records  # 031 Task 13
from switchboard.config import Config, LinearSettings
from switchboard.core.service import Core, NotFound
from switchboard.core.store import INSTALL_SECRET_KEY
from switchboard.workflow import (
    exfil_scan,  # M4S final fix A
    records,
)

# UNUSED since the M4L wave-1 fixes (I4): comment ids are keyed by the
# install secret now (a uuid5 of a public namespace was predictable).
SB_NAMESPACE = uuid.UUID("6f1d7c3e-5b0a-4c1e-9a43-2d8b8f0e6a51")
SECRET_BYTES = 32
MILESTONES = ("plan_approved", "pr_opened", "stopped")

SUMMARY_CAP = 1000
CRITERION_CAP = 200
MAX_CRITERIA = 10
TITLE_CAP = 200
ELLIPSIS = "…"
ZWJ = "‍"
DASH = "—"

# C0 controls except \t and \n (\r goes too), DEL, C1 controls, and the
# bidirectional marks/overrides/isolates (as workflow/body.py).
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‎‏؜‪-‮⁦-⁩]")
_MENTION = re.compile(r"@(?=\w)")
_LINK = re.compile(r"(!?)\[([^\]\n]*)\]\(([^)\s]*)[^)\n]*\)")
_BLANKS = re.compile(r"\n{4,}")
# M4's PR receipt URL, as Core will print it: https, and nothing that could
# end a Markdown link or start new syntax.
_PR_URL = re.compile(r"https://[^\s<>()\[\]`\"'\\]+")

# Why a draft is not approved, by M4's `unresolved_source` (the correction
# source of the cap question; a cap raised before M4 recorded it: review).
NOT_APPROVED_WHY = {
    "review": "not approved by review",
    "validation": "not approved: validation failures unresolved",
    # M4S Task 18: the gate covers CI config too (spec §2 wording).
    "agent_config": "not approved: agent or CI configuration changes denied",
    # end M4S Task 18
    # M4S Task 20
    "exfil_scan": "not approved: a possible secret or data leak was sent back",
    # end M4S Task 20
}


def comment_uuid(op_key: str, secret: bytes) -> str:
    """The comment's client-chosen id: the same in every process of this
    install, so a replayed `commentCreate` is refused by Linear instead of
    posting twice. M4L wave-1 fixes (I4): HMAC-SHA256(install secret,
    op_key) with the UUID v4 version and variant bits set (Linear documents
    the id as a v4), so nobody who knows the op-key scheme can predict the
    id and post under it first."""
    if not isinstance(secret, bytes) or len(secret) < SECRET_BYTES:
        raise ValueError("comment ids need the 32-byte install secret")
    digest = hmac.new(secret, op_key.encode(), hashlib.sha256).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


@dataclass(frozen=True)
class Facts:
    task_id: str
    title: str
    issue_id: str
    identifier: str
    wf_status: str
    plan_summary: str | None  # None: no approved plan yet
    criteria: tuple[str, ...]
    pr: dict | None  # the succeeded `pr` publication op's receipt
    plan_op_exists: bool
    base_url: str
    # M4 final product: the not-approved draft's source (the publish step's
    # `unresolved_source`); None for an approved PR.
    unresolved_source: str | None = None
    # M4L wave-1 fixes (I4): the install secret (kv `install_secret`) that
    # keys comment ids; desired_ops refuses to derive without it.
    id_secret: bytes = b""


@dataclass(frozen=True)
class OpSpec:
    kind: Literal["comment", "state", "attachment"]
    milestone: str
    op_key: str
    request: dict


# --- reading -------------------------------------------------------------------


def _plan(core: Core, output_id: str) -> tuple[str, tuple[str, ...]]:
    try:
        body = records.get_output(core, output_id).body
    except NotFound:
        body = None
    if not isinstance(body, dict):
        return "", ()
    summary = body.get("summary_plain")
    crit = body.get("acceptance_criteria")
    return (
        summary if isinstance(summary, str) else "",
        tuple(c for c in crit if isinstance(c, str)) if isinstance(crit, list) else (),
    )


def _pr(core: Core, wf_id: str) -> tuple[dict | None, str | None]:
    """The newest succeeded `pr` op's receipt and, for a not-approved draft,
    its publish step's `unresolved_source`."""
    ops = [
        op
        for op in records.ops_of(core, wf_id)
        if op.kind == "pr" and op.state == "succeeded" and isinstance(op.receipt, dict)
    ]
    if not ops:
        # 031 Task 13 (R5): a composed task's PR is its finish(pr), not a pr op
        return compose_records.pr_receipt(core, wf_id), None
        # end 031 Task 13
    op = ops[-1]
    source = None
    if op.receipt.get("not_approved"):
        for step in reversed(records.steps_of(core, wf_id)):
            if (
                step.kind == "publish"
                and step.input.get("candidate_id") == op.candidate_id
            ):
                raw = step.input.get("unresolved_source")
                source = raw if isinstance(raw, str) else None
                break
    return dict(op.receipt), source


def facts(core: Core, config: Config, task_id: str) -> Facts | None:
    """Everything write-back needs for one task, from recorded rows only.
    None when the task has no Linear row or no workflow. Never writes."""
    li = core.conn.execute(
        "SELECT issue_id, identifier FROM linear_issues WHERE task_id = ?", (task_id,)
    ).fetchone()
    wf = records.workflow_for_task(core, task_id)
    if li is None or wf is None:
        return None
    summary: str | None = None
    criteria: tuple[str, ...] = ()
    if wf.approved_plan_id:
        summary, criteria = _plan(core, wf.approved_plan_id)
    pr, source = _pr(core, wf.id)
    # M4L final fixes (16), spec U13: "an earlier write-back" is one that
    # reached Linear (a succeeded plan op), not merely a journaled one.
    plan_op = core.conn.execute(
        "SELECT 1 FROM linear_ops WHERE task_id = ? AND milestone = 'plan_approved'"
        " AND state = 'succeeded'",
        (task_id,),
    ).fetchone()
    return Facts(
        task_id=task_id,
        title=core.get_task(task_id).title,
        issue_id=li["issue_id"],
        identifier=li["identifier"],
        wf_status=wf.status,
        plan_summary=summary,
        criteria=criteria,
        pr=pr,
        plan_op_exists=plan_op is not None,
        base_url=config.settings.base_url,
        unresolved_source=source,
        id_secret=_install_secret(core),  # M4L wave-1 fixes (I4)
    )


def _install_secret(core: Core) -> bytes:
    """Read only: Core makes it when it opens the database (store.connect)."""
    raw = core.get_kv(INSTALL_SECRET_KEY)
    secret = bytes.fromhex(raw) if raw else b""
    if len(secret) < SECRET_BYTES:
        raise RuntimeError("the install secret is missing from the database")
    return secret


# --- deriving ------------------------------------------------------------------


def _valid_pr(pr: Any) -> bool:
    if not isinstance(pr, dict):
        return False
    number, url = pr.get("number"), pr.get("url")
    return (
        isinstance(number, int)
        and not isinstance(number, bool)
        and number > 0
        and isinstance(url, str)
        and _PR_URL.fullmatch(url) is not None
    )


def _why(f: Facts) -> str:
    return NOT_APPROVED_WHY.get(f.unresolved_source or "review", "not approved")


def desired_ops(f: Facts, s: LinearSettings) -> list[OpSpec]:
    """The operations the recorded rows call for (spec §6.1), in a fixed
    order with stable keys. Nothing before the plan is approved; nothing for
    a delivery stopped before Linear was told it started."""
    if not s.write_back:
        return []
    if len(f.id_secret) < SECRET_BYTES:  # M4L wave-1 fixes (I4)
        raise ValueError("Facts carry no install secret")
    stopped = f.wf_status in ("cancelled", "manual")
    if stopped and not f.plan_op_exists:
        return []
    ops: list[OpSpec] = []

    def add(
        kind: Literal["comment", "state", "attachment"], milestone: str, request: dict
    ) -> None:
        key = f"{kind}:{f.issue_id}:{milestone}"
        if kind == "comment":
            request = {**request, "comment_id": comment_uuid(key, f.id_secret)}
        ops.append(OpSpec(kind, milestone, key, {"issue_id": f.issue_id, **request}))

    if f.plan_summary is not None:  # approved_plan_id is set
        add("comment", "plan_approved", {"body": render_comment("plan_approved", f)})
        if s.write_state:
            add(
                "state",
                "plan_approved",
                {"target": "started", "state_name": s.started_state},
            )
    if f.wf_status == "delivered" and _valid_pr(f.pr):
        assert f.pr is not None
        pr = f.pr
        if pr.get("not_approved"):
            sub = f"Draft {DASH} {_why(f)}"
        else:
            sub = "Draft" if pr.get("draft") else "Ready for review"
        title = _plain(f"PR #{pr['number']}: {f.title}", TITLE_CAP)
        add(
            "attachment",
            "pr_opened",
            {"url": pr["url"], "title": title, "subtitle": sub},
        )
        add("comment", "pr_opened", {"body": render_comment("pr_opened", f)})
        if s.write_state and not pr.get("not_approved"):
            add(
                "state", "pr_opened", {"target": "review", "state_name": s.review_state}
            )
    if stopped:
        add("comment", "stopped", {"body": render_comment("stopped", f)})
    return ops


# --- text ----------------------------------------------------------------------


def _cap(text: str, cap: int) -> str:
    return text if len(text) <= cap else text[: cap - 1] + ELLIPSIS


def _plain(text: str, cap: int) -> str:
    """One line of plain text (a Linear attachment title is not Markdown)."""
    return _cap(" ".join(_CONTROL.sub("", text).split()), cap)


def _inert(text: str, cap: int) -> str:
    """Agent text for a fenced block: no controls, no backtick (so nothing
    inside can close the fence), at most two blank lines in a row, capped."""
    text = _CONTROL.sub("", text).replace("`", "'")
    return _cap(_BLANKS.sub("\n\n\n", text).strip("\n"), cap)


def _fenced(text: str) -> str:
    return f"```text\n{text}\n```"


def neutralise(text: str, cap: int) -> str:
    """The plan's Markdown neutraliser for text rendered outside a fence:
    controls dropped, raw HTML escaped, `@mentions` broken with a zero-width
    joiner, links to non-https targets reduced to their text, at most two
    blank lines in a row, capped.

    UNUSED by `render_comment`: M4's security review keeps agent text out of
    Markdown entirely (fenced, `_inert`); kept as the plan's interface."""
    text = _CONTROL.sub("", text)

    def link(m: re.Match[str]) -> str:
        return m.group(0) if m.group(3).startswith("https://") else m.group(2)

    text = _LINK.sub(link, text)
    text = html.escape(text, quote=False)
    text = _MENTION.sub("@" + ZWJ, text)
    return _cap(_BLANKS.sub("\n\n\n", text), cap)


def render_comment(milestone: str, f: Facts) -> str:
    """The comment Core posts for a milestone (spec §6.4): first line
    **Switchboard**, last line the task id and its dashboard URL."""
    foot = f"\n\nTask `{f.task_id}` · {f.base_url}/app/tasks/{f.task_id}"
    if milestone == "plan_approved":
        building = f.wf_status in ("active", "waiting_operator")
        head = "plan approved, building now" if building else "plan approved"
        summary = _inert(f.plan_summary or "", SUMMARY_CAP) or "(no summary recorded)"
        text = f"**Switchboard** · {head}\n\n{_fenced(summary)}"
        if f.criteria:
            lines = [
                "- "
                + _cap(" ".join(_inert(c, 10 * CRITERION_CAP).split()), CRITERION_CAP)
                for c in f.criteria[:MAX_CRITERIA]
            ]
            if len(f.criteria) > MAX_CRITERIA:
                lines.append(f"- {ELLIPSIS} and {len(f.criteria) - MAX_CRITERIA} more")
            text += "\n\nAcceptance criteria:\n\n" + _fenced("\n".join(lines))
        return text + foot
    if milestone == "pr_opened":
        pr = f.pr or {}
        url = pr.get("url") if _valid_pr(pr) else None
        if pr.get("not_approved"):
            note = f"\n\nDraft {DASH} **{_why(f)}**. Do not merge without reviewing it."
        elif pr.get("draft"):
            note = "\n\nOpened as a draft."
        else:
            note = ""
        return (
            f"**Switchboard** · pull request opened: {url or '(unknown)'}{note}{foot}"
        )
    if milestone == "stopped":
        how = (
            "cancelled by the operator"
            if f.wf_status == "cancelled"
            else "taken over manually; Switchboard will not publish it"
        )
        return f"**Switchboard** · delivery stopped: {how}.{foot}"
    raise ValueError(f"unknown milestone {milestone!r}")


# M4S final fix A (C1): every request's text is scanned before it is sent ---------
#
# A plan summary and criteria (planner text) reach Linear in the
# `plan_approved` comment, a task title in the PR attachment. The outbox runs
# `request_findings` over every comment and attachment request before each
# send (Rule-of-Two probe: security/published.py checks this very function);
# a finding holds the op (outbox.py).
REQUEST_TEXTS = ("body", "title", "subtitle")


def request_texts(request: dict) -> list[tuple[str, str]]:
    return [
        (f"(Linear {key})", value)
        for key in REQUEST_TEXTS
        if isinstance(value := request.get(key), str)
    ]


def request_findings(request: dict) -> exfil_scan.ScanResult:
    return exfil_scan.scan_published(request_texts(request))


def request_sha256(request: dict) -> str:
    """What the operator's Allow (a retry of the held op) is bound to."""
    return exfil_scan.published_sha256(
        [("request", json.dumps(request, sort_keys=True))]
    )


# end M4S final fix A


# --- states --------------------------------------------------------------------


def forward_target_ok(
    target: Literal["started", "review"],
    *,
    current_type: str,
    current_id: str,
    target_id: str,
) -> bool:
    """Spec §6.3: a state op only moves an issue forward, never into or out
    of `completed`/`canceled`. False for the current state itself (the
    caller records it adopted, not moved)."""
    if current_id == target_id:
        return False
    if target == "started":
        return current_type in ("triage", "backlog", "unstarted")
    return current_type in ("triage", "backlog", "unstarted", "started")
