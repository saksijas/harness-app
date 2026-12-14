"""The GitHub review: a COMMENT body plus inline comments on changed lines.

Ported from reviewer-agent ``src/agent/render.ts`` (dcd38b2), plus:

* the first line discloses that this is an agent review, who requested it,
  and whose account it was posted from (reviews post under the operator's
  own login);
* every inline comment and the body carry the ``WRITE_MARKER`` marker, so
  the closure audit on a later re-review reads them as the agent, not a human;
* the body's last line is the per-head marker naming the head sha and the
  release, which is what dedup looks for.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from switchboard.pr_review.findings import Finding
from switchboard.pr_review.markers import (
    AGENT_MARKERS,
    WRITE_MARKER,
    finding_marker,
    marker_line,
)
from switchboard.pr_review.status import LEGACY_STATUSES, Gate

if TYPE_CHECKING:
    from switchboard.pr_review.github import ChangedFile, PullRequest

#: GitHub rejects review bodies over 65,536 characters; stay well under.
MAX_BODY_CHARS: Final = 60000
MAX_COMMENT_CHARS: Final = 20000
#: The verifier's confirming steps shown per finding (all are in the run).
MAX_VERIFICATION_STEPS: Final = 4
_TRUNCATED: Final = "\n\n…(truncated)"
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_MARKER = re.compile(
    r"<!-- (?:"
    + "|".join(re.escape(name) for name in AGENT_MARKERS)
    + r") sha=([0-9a-f]{40}) release=([0-9a-f]+) -->"
)


def head_marker(head_sha: str, release: str) -> str:
    return marker_line(head_sha, release)


#: The status under its name before the blocking/gated split, for one
#: release, so a parser of the old names (a fixer loop) has time to switch.
_LEGACY_NAMES: Final = {new: old for old, new in LEGACY_STATUSES.items()}


def status_marker(status: str, blocking: int, gated: int, unasked: int) -> str:
    """A machine-readable line for agents that act on reviews: act on
    ``blocking`` only; ``gated`` items are for people, never for a commit."""

    legacy = _LEGACY_NAMES.get(status, status)
    return (
        f"<!-- {WRITE_MARKER} status={status} blocking={blocking} gated={gated} "
        f"gated-not-requested={unasked} legacy-status={legacy} -->"
    )


def comment_marker(finding_id: str) -> str:
    return finding_marker(finding_id)


def parse_head_marker(body: str) -> tuple[str, str] | None:
    """``(head sha, release)`` of a Harness review body, else ``None``."""

    match = _MARKER.search(body)
    return (match.group(1), match.group(2)) if match else None


def commentable_lines(patch: str) -> set[int]:
    """Head-side line numbers in ``patch`` that are added or context lines."""

    lines: set[int] = set()
    following = 0
    in_hunk = False
    for raw in patch.removesuffix("\n").split("\n"):
        header = _HUNK.match(raw)
        if header:
            following = int(header.group(1))
            in_hunk = True
            continue
        if not in_hunk or raw.startswith("\\") or raw.startswith("-"):
            continue
        if raw.startswith("+") or raw.startswith(" ") or raw == "":
            lines.add(following)
            following += 1
    return lines


class CommentIndex:
    """Which ``path:line`` GitHub will accept an inline comment on. GitHub
    rejects the whole review (422) for one bad anchor."""

    def __init__(self, files: tuple[ChangedFile, ...]) -> None:
        self._lines = {
            f.path: (commentable_lines(f.patch) if f.patch else set())
            for f in files
            if f.status != "removed"
        }

    def can_comment(self, path: str | None, line: int | None) -> bool:
        return bool(path and line and line in self._lines.get(path, set()))


def render_finding(finding: Finding) -> str:
    """The title line, then (INFRA-645) the plain ``summary_plain`` paragraph
    with the technical detail folded in a ``<details>`` block. A finding with
    no summary (an older stored one, a gate or closure finding) renders its
    detail flat, as before."""

    title = (
        f"**[{finding.severity}] {finding.category} · {finding.id}: {finding.title}**"
    )
    detail = [
        finding.body,
        "",
        "**Evidence**",
        *(f"{i}. {step}" for i, step in enumerate(finding.evidence, 1)),
        "",
        f"**Fix:** {finding.fix}",
    ]
    if finding.lender_example:
        detail.append(f"**Example:** {finding.lender_example}")
    if finding.verification:
        shown = finding.verification[:MAX_VERIFICATION_STEPS]
        detail += ["", "**Verified at head:** " + "; ".join(shown)]
    if not finding.summary_plain:
        text = "\n".join([title, "", *detail])
        if len(text) > MAX_COMMENT_CHARS:
            text = text[: MAX_COMMENT_CHARS - len(_TRUNCATED)] + _TRUNCATED
        return text
    head = "\n".join(
        [
            title,
            "",
            finding.summary_plain,
            "",
            "<details><summary>Technical detail</summary>",
            "",
        ]
    )
    tail = "\n\n</details>"
    inner = "\n".join(detail)
    room = MAX_COMMENT_CHARS - len(head) - len(tail)
    if len(inner) > room:
        inner = inner[: max(room - len(_TRUNCATED), 0)] + _TRUNCATED
    return head + inner + tail


@dataclass(frozen=True)
class ReviewView:
    """Everything the body shows (the reviewed result, not the pipeline)."""

    premise: str
    final_status: str
    status_reasons: tuple[str, ...]
    #: Why a human must make the call (the reviewer's escalation lines).
    escalations: tuple[str, ...]
    #: GitHub logins an escalation names (``rules.<repo>.escalation``).
    escalate_to: tuple[str, ...]
    findings: tuple[Finding, ...]
    not_verified: tuple[str, ...]
    debt_added: tuple[str, ...]
    debt_removed: tuple[str, ...]
    dead_code: tuple[str, ...]
    reviewed_lines: int
    passes: tuple[str, ...]
    refuted: int
    usage_line: str
    #: What this review covered (incremental since an earlier head, or full
    #: and why); ``None`` on a PR's first review.
    scope_note: str | None = None
    #: An incremental re-review: ``"F2: resolved — why"`` per earlier finding.
    prior_outcomes: tuple[str, ...] = ()
    #: What the merge waits on outside the code (:func:`status.gates`).
    gates: tuple[Gate, ...] = ()


@dataclass(frozen=True)
class ReviewDraft:
    commit_id: str
    body: str
    comments: tuple[dict[str, Any], ...]
    #: The same review with every finding in the body (inline anchor rejected).
    body_without_inline: str

    @property
    def inline_count(self) -> int:
        return len(self.comments)


def _table_row(finding: Finding) -> str:
    title = " ".join(finding.title.split()).replace("|", "\\|")
    where = "PR-wide"
    if finding.path:
        line = f":{finding.line}" if finding.line else ""
        where = f"`{finding.path.replace('|', '\\|')}{line}`"
    cells = (finding.id, finding.severity, finding.category, title, where)
    return "| " + " | ".join(cells) + " |"


def render_review(
    *,
    view: ReviewView,
    pr: PullRequest,
    files: tuple[ChangedFile, ...],
    requester: str,
    poster: str,
    release: str,
    profile_id: str,
) -> ReviewDraft:
    index = CommentIndex(files)
    # A gated finding is never an inline thread: a fixer agent answers
    # threads, and nothing in a gated finding is for a commit.
    inline = [
        f
        for f in view.findings
        if f.severity != "gated" and index.can_comment(f.path, f.line)
    ]
    anchored = {f.id for f in inline}
    unanchored = tuple(f for f in view.findings if f.id not in anchored)
    comments = tuple(
        {
            "path": f.path,
            "line": f.line,
            "side": "RIGHT",
            "body": f"{render_finding(f)}\n\n{comment_marker(f.id)}",
        }
        for f in inline
    )
    common = {
        "view": view,
        "pr": pr,
        "requester": requester,
        "poster": poster,
        "release": release,
        "profile_id": profile_id,
    }
    return ReviewDraft(
        commit_id=pr.head_sha,
        body=_render_body(unanchored=unanchored, **common),
        comments=comments,
        body_without_inline=_render_body(unanchored=view.findings, **common),
    )


def _prior_section(view: ReviewView) -> list[str]:
    if not view.prior_outcomes:
        return []
    return [
        "**Previous findings at this head:**",
        *(f"- {line}" for line in view.prior_outcomes[:40]),
        "",
    ]


def _render_body(
    *,
    view: ReviewView,
    pr: PullRequest,
    requester: str,
    poster: str,
    release: str,
    profile_id: str,
    unanchored: tuple[Finding, ...],
) -> str:
    blocking = sum(1 for f in view.findings if f.severity == "blocking")
    non_blocking = sum(1 for f in view.findings if f.severity == "non-blocking")
    unasked = sum(1 for g in view.gates if not g.requested)
    gated = f"{len(view.gates)} gated" + (
        f" ({unasked} not requested)" if unasked else ""
    )
    marker = (
        status_marker(view.final_status, blocking, len(view.gates), unasked)
        + "\n"
        + head_marker(pr.head_sha, release)
    )
    premise = view.premise[:6000] + (_TRUNCATED if len(view.premise) > 6000 else "")
    head = [
        f"🤖 **Switchboard PR review**, requested by {requester}. Posted from "
        f"@{poster}'s account; not a personal review.",
        "",
        f"Reviewed head `{pr.head_sha[:7]}`.",
        "",
        *((view.scope_note, "") if view.scope_note else ()),
        *_prior_section(view),
        "### Premise and status",
        premise or "_(no premise returned)_",
        "",
        f"**Status:** `{view.final_status}` · {blocking} blocking · {gated} · "
        f"{non_blocking} non-blocking",
        "",
        *(f"- {reason}" for reason in view.status_reasons),
        "",
        *_escalation_section(view),
        "### Findings",
    ]
    debt = [
        *(f"- **Debt added:** {item}" for item in view.debt_added),
        *(f"- **Debt removed:** {item}" for item in view.debt_removed),
        *(f"- **Dead code:** {item}" for item in view.dead_code),
    ]
    footer = (
        f"<sub>release `{release}` · profile `{profile_id}` · Triage: "
        f"{view.reviewed_lines} reviewed lines · passes: "
        f"{', '.join(view.passes) or 'none'} · {view.refuted} candidate(s) refuted by "
        f"verification · {view.usage_line}</sub>"
    )
    rows = [_table_row(f) for f in view.findings]
    not_verified = [f"- {item}" for item in view.not_verified]

    def pre() -> list[str]:
        out = list(head)
        if not view.findings:
            out.append("No findings.")
        else:
            out += [
                "| # | Severity | Category | Finding | Where |",
                "|---|---|---|---|---|",
                *rows,
            ]
            if len(rows) < len(view.findings):
                out.append(
                    f"| … | | | {len(view.findings) - len(rows)} more row(s) "
                    "truncated | |"
                )
        return out

    def post() -> list[str]:
        out: list[str] = []
        if debt:
            out += ["", "### Tech debt and dead code", *debt]
        if view.not_verified:
            out += ["", "### Not verified", *not_verified]
            if len(not_verified) < len(view.not_verified):
                out.append(
                    f"- …{len(view.not_verified) - len(not_verified)} more item(s) "
                    "truncated"
                )
        out += ["", footer, "", marker]
        return out

    def assemble(details: list[str]) -> str:
        return "\n".join([*pre(), *details, *post()])

    # Over the cap: shed table rows, then not-verified items; never the marker.
    while len(assemble([])) > MAX_BODY_CHARS and rows:
        rows = rows[:-1]
    while len(assemble([])) > MAX_BODY_CHARS and not_verified:
        not_verified = not_verified[:-1]
    if len(assemble([])) > MAX_BODY_CHARS:
        return _capped(assemble([]), footer, marker)
    if not unanchored:
        return assemble([])

    def section(entries: list[str], omitted: int) -> list[str]:
        note = (
            [
                f"…{omitted} more finding(s) truncated from this body; see the inline "
                "comments or `pr-review show`."
            ]
            if omitted
            else []
        )
        return ["", "### Details (not on a changed line)", "", *entries, *note]

    entries = [f"{render_finding(f)}\n" for f in unanchored]
    full = assemble(section(entries, 0))
    if len(full) <= MAX_BODY_CHARS:
        return full
    kept: list[str] = []
    for entry in entries:
        candidate = [*kept, entry]
        if (
            len(assemble(section(candidate, len(entries) - len(candidate))))
            > MAX_BODY_CHARS
        ):
            break
        kept.append(entry)
    return _capped(assemble(section(kept, len(entries) - len(kept))), footer, marker)


#: What a gated-only review says outright (fixers act on ``blocking`` only).
NOTHING_TO_CODE: Final = (
    "**Nothing to code.** No finding is blocking: no commit by the author "
    "clears what is left. Fixer agents act on `blocking` findings only."
)

_GATE_LABELS: Final = {
    "call": "Needs a call",
    "verdict class": "Named verdict",
    "sign-off": "Sign-off",
    "holds": "Holds",
}


def _escalation_section(view: ReviewView) -> list[str]:
    """What the merge waits on outside the code, ahead of the findings: one
    line per gate, with whether anyone it names was asked on GitHub. Nothing
    here is for the author to fix with a commit."""

    if not view.gates:
        return []
    who = ", ".join(view.escalate_to)
    lines = [
        "### Gated",
        "The merge waits on these, not on code: no commit clears them. Each "
        "line names who clears it. This review does not approve security, "
        "migration, money-path or binding-widening work; the person named "
        "gives that verdict and says what they checked."
        + (f" Design and engineering calls go to {who}." if who else ""),
        "",
    ]
    lines += [
        gate_line(n, gate, view.escalate_to) for n, gate in enumerate(view.gates, 1)
    ]
    lines.append("")
    if any(f.severity == "blocking" for f in view.findings):
        lines += ["The blocking findings below still stand.", ""]
    elif view.final_status == "gated":
        lines += [NOTHING_TO_CODE, ""]
    return lines


def gate_line(number: int, gate: Gate, owners: tuple[str, ...]) -> str:
    """``- G1 · Sign-off (requested): <who clears it, and how>``."""

    text = _without_owner_mentions(gate.text, owners)
    asked = "requested" if gate.requested else "**not requested**"
    return f"- G{number} · {_GATE_LABELS[gate.kind]} ({asked}): {text[:1000]}"


def render_gate_recheck(
    *,
    pr: PullRequest,
    results: tuple[Any, ...],
    findings: tuple[Finding, ...],
    final_status: str,
    status_reasons: tuple[str, ...],
    previous_url: str | None,
    escalate_to: tuple[str, ...],
    requester: str,
    poster: str,
    release: str,
    profile_id: str,
    usage_line: str,
) -> ReviewDraft:
    """The body of a gate re-check (:mod:`switchboard.pr_review.gatecheck`):
    which gates cleared and on what, which are still open. No findings are
    repeated and no inline comment is made: the review at this head stands."""

    blocking = sum(1 for f in findings if f.severity == "blocking")
    non_blocking = sum(1 for f in findings if f.severity == "non-blocking")
    still = [r for r in results if not r.cleared]
    unasked = sum(1 for r in still if not r.gate.requested)
    gated = f"{len(still)} gated" + (f" ({unasked} not requested)" if unasked else "")
    link = (
        f"[review at this head]({previous_url})"
        if previous_url
        else "review at this head"
    )
    lines = [
        f"🤖 **Switchboard gate re-check**, requested by {requester}. Posted from "
        f"@{poster}'s account; not a personal review.",
        "",
        f"Head `{pr.head_sha[:7]}` has no new commit since the {link}, so it was "
        "not reviewed again: only its gates were checked, against the PR's "
        "reviews, sign-off comments and release tags. No new findings; the "
        "earlier findings stand.",
        "",
        f"**Status:** `{final_status}` · {blocking} blocking · {gated} · "
        f"{non_blocking} non-blocking",
        "",
        *(f"- {reason}" for reason in status_reasons),
        "",
    ]
    cleared = [r for r in results if r.cleared]
    if cleared:
        lines += ["### Cleared", ""]
        lines += [
            f"{gate_line(r.number, r.gate, escalate_to)}\n  Cleared by: "
            f"{r.evidence[:600]}"
            for r in cleared
        ]
        lines.append("")
    if still:
        lines += ["### Gated", "The merge still waits on these, not on code.", ""]
        lines += [
            f"{gate_line(r.number, r.gate, escalate_to)}\n  Missing: {r.evidence[:600]}"
            for r in still
        ]
        lines.append("")
        if not blocking and final_status == "gated":
            lines += [NOTHING_TO_CODE, ""]
    lines += [
        f"<sub>release `{release}` · profile `{profile_id}` · gate re-check · "
        f"{usage_line}</sub>",
        "",
        status_marker(final_status, blocking, len(still), unasked),
        head_marker(pr.head_sha, release),
    ]
    body = "\n".join(lines)
    if len(body) > MAX_BODY_CHARS:
        body = _capped(
            body,
            "",
            status_marker(final_status, blocking, len(still), unasked)
            + "\n"
            + head_marker(pr.head_sha, release),
        )
    return ReviewDraft(
        commit_id=pr.head_sha, body=body, comments=(), body_without_inline=body
    )


def _without_owner_mentions(text: str, owners: tuple[str, ...]) -> str:
    """Drop the ``@`` a reviewer put before an escalation owner's login."""

    if not owners:
        return text
    logins = "|".join(re.escape(login) for login in owners)
    return re.sub(rf"@({logins})(?![A-Za-z0-9-])", r"\1", text, flags=re.IGNORECASE)


def _capped(body: str, footer: str, marker: str) -> str:
    """Last-resort hard cap that keeps the marker as the final line."""

    if len(body) <= MAX_BODY_CHARS:
        return body
    tail = f"{_TRUNCATED}\n\n{footer}\n\n{marker}"
    return body[: MAX_BODY_CHARS - len(tail)] + tail
