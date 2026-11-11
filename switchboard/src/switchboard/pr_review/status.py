"""Stage 7: the final status, computed only after verification and closure.

The model's own verdict is an input for audit, never the answer. Ported
from reviewer-agent ``src/agent/status.ts`` (dcd38b2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from switchboard.pr_review.findings import Finding

FinalStatus = Literal["merge-ready", "needs-changes", "needs-human", "incomplete"]


@dataclass(frozen=True)
class UnverifiedBlocking:
    """A blocking-severity candidate the verifier never confirmed or refuted."""

    id: str
    reason: str
    title: str


def escalation_triggers(
    *,
    findings: tuple[Finding, ...],
    escalations: tuple[str, ...],
    design_drift_findings: int | None,
) -> tuple[str, ...]:
    """Why a human must make the call: the reviewer's own escalations, plus
    the repository's design-drift count once the verified findings reach
    it (1ALL-4418)."""

    triggers = list(escalations)
    drift = sum(1 for f in findings if f.category == "design-drift")
    if design_drift_findings is not None and drift >= design_drift_findings:
        triggers.append(
            f"{drift} design-drift findings (this repository escalates at "
            f"{design_drift_findings})"
        )
    return tuple(triggers)


def final_status(
    *,
    findings: tuple[Finding, ...],
    model_verdict: str,
    not_verified: tuple[str, ...],
    cost_known: bool,
    unverified_blocking: tuple[UnverifiedBlocking, ...],
    closure_unavailable: bool,
    escalations: tuple[str, ...] = (),
) -> tuple[FinalStatus, tuple[str, ...]]:
    """Precedence: an escalation (:func:`escalation_triggers`) ->
    ``needs-human``, so the review neither approves nor blocks on its own
    call; else a confirmed blocking finding -> ``needs-changes``; else
    ``incomplete`` (a blocking candidate unverified, or closure unavailable);
    else ``merge-ready``. Size never decides the status: an oversized PR is
    reviewed seam by seam and judged on its findings."""

    blocking = sum(1 for f in findings if f.severity == "blocking")
    incomplete = bool(unverified_blocking) or closure_unavailable
    status: FinalStatus
    if escalations:
        status = "needs-human"
    elif blocking:
        status = "needs-changes"
    elif incomplete:
        status = "incomplete"
    else:
        status = "merge-ready"
    reasons: list[str] = []
    if escalations:
        reasons.append(f"needs a human's call ({len(escalations)} trigger(s))")
    if blocking:
        reasons.append(f"{blocking} blocking finding(s)")
    elif incomplete:
        for item in unverified_blocking:
            reasons.append(
                f"blocking candidate {item.id} not verified ({item.reason}): "
                f"{item.title}"
            )
        if closure_unavailable:
            reasons.append(
                "closure audit unavailable; earlier review findings were not checked"
            )
    # The model has no `incomplete`; disagreement only means something otherwise.
    if status != "incomplete" and status != model_verdict:
        reasons.append(
            "model verdict disagreed with findings; deterministic status takes "
            "precedence"
        )
    if not cost_known:
        reasons.append("usage unknown")
    if not_verified:
        reasons.append(
            f"{len(not_verified)} item(s) not verified; status covers completed "
            "checks only"
        )
    return status, tuple(reasons)
