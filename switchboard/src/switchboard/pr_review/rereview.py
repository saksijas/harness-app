"""Incremental re-review: review what changed since the PR's last review.

A PR is reviewed again on every push it is asked about. The first review
reads the whole PR. A later one, when the PR already has a posted review
made with the same review knowledge, starts from that review: the reviewer
gets its findings and the PR's change since then, re-checks every earlier
finding at the new head, and reviews the changed files (and what they
affect) at full depth. The files the earlier review saw unchanged are not
re-reviewed for their own sake; the whole diff stays readable for context.

There is no size cut-off. A review is full when it has to be: no earlier
posted review, the request asked for ``full``, the review knowledge (skill,
references, calibration, rules) changed since the earlier review, or the
earlier head can no longer be read.

A still-open earlier finding whose evidence files did not change keeps its
earlier verification (same code, same claim); one whose evidence changed
is verified again like any new candidate.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from switchboard.pr_review.findings import Finding, PriorOutcome

if TYPE_CHECKING:
    from switchboard.pr_review.workspace import PriorDelta

#: Only the reviewer's own findings carry over; gate (S*) and closure (C*)
#: findings are recomputed by every review.
_REVIEWER_ID: Final = re.compile(r"^F\d+$")
_EVIDENCE_PATH: Final = re.compile(
    r"^\s*`?([^\s:`]+?\.[A-Za-z0-9]+|[^\s:`]+/[^\s:`]+)`?:"
)


@dataclass(frozen=True)
class PriorReview:
    """The PR's previous posted review, as an incremental re-review uses it."""

    run_id: str
    head_sha: str
    url: str | None
    final_status: str | None
    findings: tuple[Finding, ...]
    delta: PriorDelta

    @property
    def short_head(self) -> str:
        return self.head_sha[:7]


def finding_from_json(data: Mapping[str, Any]) -> Finding | None:
    """A stored finding (``pr_review_runs.findings_json``) back as data;
    ``None`` for one too malformed to re-check."""

    try:
        return Finding(
            id=str(data["id"]),
            severity=data["severity"],
            category=str(data["category"]),
            title=str(data["title"]),
            body=str(data.get("body") or ""),
            path=data.get("path") or None,
            line=data.get("line") if isinstance(data.get("line"), int) else None,
            evidence=tuple(str(step) for step in data.get("evidence") or ()),
            fix=str(data.get("fix") or ""),
            lender_example=data.get("lender_example") or None,
            verification=tuple(str(step) for step in data.get("verification") or ()),
            summary_plain=data.get("summary_plain") or None,
            prior_id=data.get("prior_id") or None,
            carried_from=data.get("carried_from") or None,
        )
    except (KeyError, TypeError):
        return None


def prior_findings(findings_json: str | None) -> tuple[Finding, ...]:
    try:
        raw = json.loads(findings_json or "[]")
    except ValueError:
        return ()
    out: list[Finding] = []
    for item in raw if isinstance(raw, list) else ():
        if isinstance(item, dict) and _REVIEWER_ID.match(str(item.get("id", ""))):
            finding = finding_from_json(item)
            if finding is not None:
                out.append(finding)
    return tuple(out)


def knowledge_key(prompts_hash: str, rules_digest: str) -> str:
    """What decides whether an earlier review's coverage still counts: the
    skill, references and calibration (``prompts_hash``) and the
    repository's rules. A change to either reviews the whole PR again."""

    return f"{prompts_hash}:{rules_digest}"


def full_reason(
    *,
    scope: str,
    previous: Mapping[str, Any] | None,
    key: str,
) -> str | None:
    """Why this review must read the whole PR, or ``None`` when it can be
    incremental (the delta is computed afterwards and may still fail)."""

    if scope == "full":
        return "a full review was asked for"
    if previous is None:
        return "first review of this PR"
    try:
        coverage = json.loads(previous.get("coverage_json") or "{}")
    except ValueError:
        coverage = {}
    earlier = coverage.get("knowledge_key") if isinstance(coverage, dict) else None
    if earlier is None:
        # Reviews from before incremental re-review recorded only the
        # prompts hash (the rules digest was folded into the release).
        if previous.get("prompts_hash") != key.split(":", 1)[0]:
            return "the review knowledge changed since the previous review"
        return None
    if earlier != key:
        return "the review knowledge changed since the previous review"
    return None


def evidence_files(finding: Finding) -> set[str]:
    """The repository paths a finding's location and evidence cite."""

    paths = {finding.path} if finding.path else set()
    for step in (*finding.evidence, *finding.verification):
        match = _EVIDENCE_PATH.match(step)
        if match:
            paths.add(match.group(1).lstrip("./"))
    return paths


def carry_over(finding: Finding, prior: PriorReview) -> Finding | None:
    """``finding`` (raised again as still open) with its earlier
    verification, when nothing it cites changed since; else ``None``."""

    if finding.prior_id is None:
        return None
    earlier = next((f for f in prior.findings if f.id == finding.prior_id), None)
    if earlier is None:
        return None
    cited = evidence_files(finding) | evidence_files(earlier)
    changed = set(prior.delta.changed_files) | set(prior.delta.changed_skipped)
    if not cited or cited & changed:
        return None
    return replace(
        finding,
        verification=earlier.verification or finding.verification,
        carried_from=prior.head_sha,
    )


def outcomes_summary(outcomes: tuple[PriorOutcome, ...]) -> str:
    counts = {"resolved": 0, "still-open": 0, "obsolete": 0}
    for outcome in outcomes:
        counts[outcome.status] += 1
    return ", ".join(f"{n} {status}" for status, n in counts.items() if n) or "none"
