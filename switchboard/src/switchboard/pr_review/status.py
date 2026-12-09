"""Stage 7: the final status, computed only after verification and closure.

The model's own verdict is an input for audit, never the answer. Ported
from reviewer-agent ``src/agent/status.ts`` (dcd38b2).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from switchboard.pr_review.findings import Finding

FinalStatus = Literal["merge-ready", "needs-changes", "needs-human", "incomplete"]

# A Not verified item the reviewer marks as holding the verdict (a money or
# rollout question only production data or a person can settle). The model
# said "held for a human" on jo-loans #5469 and the status still came out
# merge-ready, because nothing here read Not verified (ONE-1903, #4614).
HOLD_PREFIX: Final = "Holds:"


def holds_verdict(item: str) -> bool:
    return item.strip().lower().startswith(HOLD_PREFIX.lower())


#: An escalation line that starts with this names a protected verdict class
#: (security, migration, money path, binding widening). The review never
#: approves such a PR -- a named person gives that verdict -- but, unlike a
#: design escalation, it does not outrank a confirmed blocking finding: the
#: review still requests changes.
VERDICT_CLASS_PREFIX: Final = "Verdict class:"


def is_verdict_class(line: str) -> bool:
    """Whether an escalation line names a protected verdict class."""

    return line.strip().lower().startswith(VERDICT_CLASS_PREFIX.lower())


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
    """Precedence: an escalation (:func:`escalation_triggers`) other than a
    verdict class -> ``needs-human``, so the review neither approves nor
    blocks on its own call; else a confirmed blocking finding ->
    ``needs-changes``; else ``incomplete`` (a blocking candidate unverified,
    or closure unavailable); else a verdict class, or a Not verified item
    that holds the verdict (:data:`HOLD_PREFIX`) -> ``needs-human``, so the
    review never approves security, migration, money-path or
    binding-widening work, or a PR with an open holding question; else
    ``merge-ready``. Size never decides the
    status: an oversized PR is reviewed seam by seam and judged on its
    findings."""

    blocking = sum(1 for f in findings if f.severity == "blocking")
    incomplete = bool(unverified_blocking) or closure_unavailable
    holds = tuple(item for item in not_verified if holds_verdict(item))
    calls = tuple(e for e in escalations if not is_verdict_class(e))
    classes = tuple(e for e in escalations if is_verdict_class(e))
    status: FinalStatus
    if calls:
        status = "needs-human"
    elif blocking:
        status = "needs-changes"
    elif incomplete:
        status = "incomplete"
    elif classes or holds:
        status = "needs-human"
    else:
        status = "merge-ready"
    reasons: list[str] = []
    if calls:
        reasons.append(f"needs a human's call ({len(calls)} trigger(s))")
    if classes:
        reasons.append(
            f"protected verdict class ({len(classes)}): a named person gives the "
            "verdict; this review does not approve"
        )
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
    if holds:
        reasons.append(
            f"{len(holds)} Not verified item(s) hold the verdict; a person must "
            "answer before merge"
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
