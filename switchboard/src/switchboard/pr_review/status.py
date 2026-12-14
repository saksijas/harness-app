"""Stage 7: the final status, computed only after verification and closure.

The model's own verdict is an input for audit, never the answer. Ported
from reviewer-agent ``src/agent/status.ts`` (dcd38b2).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Final, Literal

from switchboard.pr_review.findings import Finding

FinalStatus = Literal["ready", "changes-needed", "gated", "incomplete"]

#: The names before the blocking/gated split (2026-12-10). Stored runs,
#: queued effects and a model answer may still carry them for one release.
LEGACY_STATUSES: Final[dict[str, FinalStatus]] = {
    "merge-ready": "ready",
    "needs-changes": "changes-needed",
    "needs-human": "gated",
}


def canonical_status(status: str | None) -> str | None:
    """``status`` under the current names (a legacy name is translated)."""

    if status is None:
        return None
    return LEGACY_STATUSES.get(status, status)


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


GateKind = Literal["call", "verdict class", "holds", "sign-off"]
GATE_KINDS: Final[tuple[GateKind, ...]] = ("call", "verdict class", "holds", "sign-off")


@dataclass(frozen=True)
class Gate:
    """Something the merge waits on that no commit by the author clears: a
    person's call or sign-off, a protected verdict, or an open question only
    production data or an event (a release tag) settles. ``requested``: one
    of the logins the line names is a requested reviewer, or has already
    reviewed the PR as a person (not this bot)."""

    kind: GateKind
    text: str
    requested: bool

    def to_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "text": self.text, "requested": self.requested}

    @classmethod
    def from_json(cls, data: Any) -> Gate | None:
        """A stored gate (``coverage_json.gates``), or ``None`` when the
        record is not one."""

        if not isinstance(data, dict):
            return None
        kind, text = data.get("kind"), data.get("text")
        if kind not in GATE_KINDS or not isinstance(text, str) or not text:
            return None
        return cls(kind, text, bool(data.get("requested")))


def _names_any(text: str, logins: tuple[str, ...]) -> bool:
    return any(
        re.search(rf"(?<![A-Za-z0-9-]){re.escape(login)}(?![A-Za-z0-9-])", text, re.I)
        for login in logins
        if login
    )


def is_requested(text: str, asked: tuple[str, ...]) -> bool:
    """Whether a gate's text names a login asked on the PR (whole logins)."""

    return _names_any(text, asked)


def gates(
    *,
    findings: tuple[Finding, ...],
    escalations: tuple[str, ...],
    not_verified: tuple[str, ...],
    asked: tuple[str, ...] = (),
) -> tuple[Gate, ...]:
    """Every item the merge waits on outside the code, in reading order:
    human calls, verdict classes, gated findings (``F1: title``), then
    ``Holds:`` items."""

    out: list[Gate] = []
    for line in escalations:
        kind: GateKind = "verdict class" if is_verdict_class(line) else "call"
        out.append(Gate(kind, line, _names_any(line, asked)))
    for finding in findings:
        if finding.severity == "gated":
            out.append(
                Gate(
                    "sign-off",
                    # The fix names who clears it and how (the prompt asks it to).
                    f"{finding.id}: {finding.title}. {finding.fix}",
                    _names_any(f"{finding.title} {finding.fix}", asked),
                )
            )
    for item in not_verified:
        if holds_verdict(item):
            out.append(Gate("holds", item, _names_any(item, asked)))
    return tuple(out)


def final_status(
    *,
    findings: tuple[Finding, ...],
    model_verdict: str,
    not_verified: tuple[str, ...],
    cost_known: bool,
    unverified_blocking: tuple[UnverifiedBlocking, ...],
    closure_unavailable: bool,
    escalations: tuple[str, ...] = (),
    asked: tuple[str, ...] = (),
) -> tuple[FinalStatus, tuple[str, ...]]:
    """``blocking`` means the author has a commit to make; ``gated`` means the
    merge waits on something no commit clears (:func:`gates`).

    Precedence: a confirmed blocking finding -> ``changes-needed`` (even with
    gates open: the author has work); else ``incomplete`` (a blocking
    candidate unverified, or closure unavailable); else any gate ->
    ``gated``, so the review never approves security, migration, money-path
    or binding-widening work, a PR waiting on a sign-off, or one with an open
    holding question; else ``ready``. Size never decides the status: an
    oversized PR is reviewed seam by seam and judged on its findings."""

    blocking = sum(1 for f in findings if f.severity == "blocking")
    incomplete = bool(unverified_blocking) or closure_unavailable
    open_gates = gates(
        findings=findings,
        escalations=escalations,
        not_verified=not_verified,
        asked=asked,
    )
    status: FinalStatus
    if blocking:
        status = "changes-needed"
    elif incomplete:
        status = "incomplete"
    elif open_gates:
        status = "gated"
    else:
        status = "ready"
    reasons: list[str] = []
    if blocking:
        reasons.append(f"{blocking} blocking finding(s): the author fixes these")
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
    if open_gates:
        unasked = sum(1 for g in open_gates if not g.requested)
        reasons.append(
            f"{len(open_gates)} gated item(s): the merge waits on people or "
            "events, not on code" + (f" ({unasked} not requested)" if unasked else "")
        )
    # The model has no `incomplete`; disagreement only means something otherwise.
    model = canonical_status(model_verdict)
    if status != "incomplete" and status != model:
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
