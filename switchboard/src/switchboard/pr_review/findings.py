"""The finding contract, and the trust boundary for model output.

Ported from reviewer-agent ``src/agent/findings.ts`` (dcd38b2).
:func:`normalize_candidates` and :func:`normalize_verification` are the only
way model output becomes data: anything malformed is dropped or refused,
never guessed.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final, Literal

from switchboard.pr_review.config import LenderCheck

#: ``blocking``: the author has a commit to make. ``gated``: the merge waits
#: on something no commit clears (a hand-written sign-off the checklist asks
#: for); its ``fix`` names who clears it. ``non-blocking``: worth fixing,
#: never a merge stop.
Severity = Literal["blocking", "gated", "non-blocking"]
SEVERITIES: Final[tuple[Severity, ...]] = ("blocking", "gated", "non-blocking")

CATEGORIES: Final = (
    "pricing",
    "rollout",
    "auth-tenant",
    "audience",
    "contract-drift",
    "duplicate-diverge",
    "dead-code",
    "debt-added",
    "debt-removed",
    "test-gap",
    "correctness",
    "scope",
    "closure",
    "design-drift",
)

Verdict = Literal["ready", "changes-needed", "gated"]
VERDICTS: Final[tuple[Verdict, ...]] = ("ready", "changes-needed", "gated")
#: The model verdicts before the blocking/gated split, still read for a release.
_LEGACY_VERDICTS: Final[dict[str, Verdict]] = {
    "merge-ready": "ready",
    "needs-changes": "changes-needed",
    "needs-human": "gated",
}

MAX_FINDINGS: Final = 40
MAX_TITLE: Final = 140
MAX_BODY: Final = 6000
MAX_EVIDENCE: Final = 12
MAX_ESCALATIONS: Final = 10


class InvalidModelOutput(ValueError):
    """Model output that cannot be read as the schema requires."""


@dataclass(frozen=True)
class Finding:
    id: str
    severity: Severity
    category: str
    title: str
    #: Markdown: what is wrong and its consequence.
    body: str
    path: str | None
    line: int | None
    #: Ordered ``file:line`` steps proving the defect at HEAD.
    evidence: tuple[str, ...]
    fix: str
    #: A repository with a ``lender_check`` rule: ``Lender > credit box``
    #: from a production lender.
    lender_example: str | None = None
    #: The verifier's confirming ``file:line`` steps, kept apart from the
    #: reviewer's evidence (they mostly restate it).
    verification: tuple[str, ...] = ()
    #: INFRA-645: one plain-language paragraph for a product reader. Required
    #: on a finding the Reviewer creates; optional on an older stored finding
    #: and on the harness's own gate and closure findings.
    summary_plain: str | None = None
    #: An incremental re-review: the id this finding had in the PR's
    #: previous posted review (it is still open), or ``None`` for a new one.
    prior_id: str | None = None
    #: Verified on the previous head and none of its evidence files changed
    #: since: the earlier verification stands (no verifier call).
    carried_from: str | None = None

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["evidence"] = list(self.evidence)
        data["verification"] = list(self.verification)
        return data

    def verified_by(self, steps: tuple[str, ...]) -> Finding:
        """The verifier's steps that the evidence does not already name."""

        known = set(self.evidence)
        return replace(
            self, verification=tuple(s for s in dict.fromkeys(steps) if s not in known)
        )


PriorStatus = Literal["resolved", "still-open", "obsolete"]
PRIOR_STATUSES: Final[tuple[PriorStatus, ...]] = ("resolved", "still-open", "obsolete")


@dataclass(frozen=True)
class PriorOutcome:
    """What an incremental re-review found of one earlier finding."""

    id: str
    status: PriorStatus
    note: str
    evidence: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "note": self.note,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True)
class CandidateReview:
    premise: str
    verdict: Verdict
    #: Why a human must make the call (the repo checklist's triggers).
    escalations: tuple[str, ...]
    debt_added: tuple[str, ...]
    debt_removed: tuple[str, ...]
    dead_code: tuple[str, ...]
    not_verified: tuple[str, ...]
    findings: tuple[Finding, ...]
    #: Empty on a full review.
    prior_findings: tuple[PriorOutcome, ...] = ()


@dataclass(frozen=True)
class Verification:
    refuted: bool
    reason: str
    evidence: tuple[str, ...] = field(default_factory=tuple)


_STR = {"type": "string"}
_STR_LIST = {"type": "array", "items": {"type": "string"}}

CANDIDATE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "premise",
        "verdict",
        "escalations",
        "debtAdded",
        "debtRemoved",
        "deadCode",
        "notVerified",
        "priorFindings",
        "findings",
    ],
    "properties": {
        "premise": {
            "type": "string",
            "description": (
                "What the PR tries to achieve, whether the diff does exactly "
                "that, and whether it sits in the owning layer. 2-6 sentences."
            ),
        },
        "verdict": {"type": "string", "enum": list(VERDICTS)},
        "escalations": {
            **_STR_LIST,
            "description": (
                "One line per escalation trigger the PR meets, naming the "
                "screens or components affected. Empty when none applies."
            ),
        },
        "debtAdded": _STR_LIST,
        "debtRemoved": _STR_LIST,
        "deadCode": _STR_LIST,
        "notVerified": {
            **_STR_LIST,
            "description": (
                "Checks you could not complete from the checkout, e.g. ones "
                "that need production data."
            ),
        },
        "priorFindings": {
            "type": "array",
            "description": (
                "An incremental re-review: one entry per finding of the previous "
                "review, checked against the code at HEAD, never the reply text. "
                "Empty on a full review."
            ),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["id", "status", "note", "evidence"],
                "properties": {
                    "id": {
                        "type": "string",
                        "description": "The previous finding's id, e.g. F2.",
                    },
                    "status": {
                        "type": "string",
                        "enum": list(PRIOR_STATUSES),
                        "description": (
                            "resolved: the defect is gone at HEAD. still-open: "
                            "it is still there (also raise it in findings with "
                            "priorId). obsolete: the earlier finding was wrong, "
                            "or the code it named is gone for another reason."
                        ),
                    },
                    "note": {"type": "string", "description": "One line: why."},
                    "evidence": {
                        **_STR_LIST,
                        "description": "file:line steps at HEAD.",
                    },
                },
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "priorId",
                    "summaryPlain",
                    "severity",
                    "category",
                    "title",
                    "body",
                    "path",
                    "line",
                    "evidence",
                    "fix",
                    "lenderExample",
                ],
                "properties": {
                    "priorId": {
                        "type": ["string", "null"],
                        "description": (
                            "The previous review's id for a finding that is still "
                            "open; null for a new finding."
                        ),
                    },
                    "summaryPlain": {
                        "type": "string",
                        "description": (
                            "One plain-language paragraph a product reader can "
                            "act on: what is wrong and why it matters, no code "
                            "identifiers. The technical detail goes in the "
                            "other fields."
                        ),
                    },
                    "severity": {
                        "type": "string",
                        "enum": list(SEVERITIES),
                        "description": (
                            "blocking: the author must fix it with a commit. "
                            "gated: the merge waits on something no commit "
                            "clears (a hand-written sign-off the checklist "
                            "asks for); `fix` names who clears it by GitHub "
                            "login. non-blocking: worth fixing, not a stop."
                        ),
                    },
                    "category": {"type": "string", "enum": list(CATEGORIES)},
                    "title": {
                        "type": "string",
                        "description": "One line, under 100 characters.",
                    },
                    "body": _STR,
                    "path": {"type": ["string", "null"]},
                    "line": {"type": ["integer", "null"]},
                    "evidence": {
                        **_STR_LIST,
                        "description": (
                            "Ordered file:line steps proving the defect at HEAD."
                        ),
                    },
                    "fix": _STR,
                    "lenderExample": {"type": ["string", "null"]},
                },
            },
        },
    },
}

VERIFICATION_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["refuted", "reason", "evidence"],
    "properties": {
        "refuted": {"type": "boolean"},
        "reason": _STR,
        "evidence": _STR_LIST,
    },
}


def severity_rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(
        item.strip() for item in value if isinstance(item, str) and item.strip()
    )


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _finding(item: Any, finding_id: str) -> Finding | None:
    if not isinstance(item, dict):
        return None
    severity = item.get("severity")
    category = item.get("category")
    title = _text(item.get("title"))
    evidence = _strings(item.get("evidence"))
    fix = _text(item.get("fix"))
    if (
        severity not in SEVERITIES
        or category not in CATEGORIES
        or not title
        or not fix
        or not evidence
    ):
        return None
    path = _text(item.get("path"))
    path = re.sub(r"^\./", "", path).lstrip("/")
    if ".." in path.split("/"):
        path = ""
    raw_line = item.get("line")
    line = (
        raw_line
        if isinstance(raw_line, int) and not isinstance(raw_line, bool) and raw_line > 0
        else None
    )
    lender = _text(item.get("lenderExample"))
    summary = _text(item.get("summaryPlain"))
    if not summary:
        raise InvalidModelOutput(
            f"finding {finding_id} is missing summaryPlain (one plain-language "
            "paragraph for a product reader is required)"
        )
    return Finding(
        id=finding_id,
        severity=severity,
        category=category,
        title=_clip(title, MAX_TITLE),
        body=_clip(_text(item.get("body")), MAX_BODY),
        path=path or None,
        line=line if path else None,
        evidence=evidence[:MAX_EVIDENCE],
        fix=fix,
        lender_example=lender or None,
        summary_plain=_clip(summary, MAX_BODY),
        prior_id=_text(item.get("priorId")) or None,
    )


def _prior(item: Any) -> PriorOutcome | None:
    if not isinstance(item, dict):
        return None
    identifier = _text(item.get("id"))
    status = item.get("status")
    if not identifier or status not in PRIOR_STATUSES:
        return None
    return PriorOutcome(
        id=identifier,
        status=status,
        note=_clip(_text(item.get("note")), MAX_TITLE * 4),
        evidence=_strings(item.get("evidence"))[:MAX_EVIDENCE],
    )


def normalize_candidates(raw: Any) -> CandidateReview:
    if not isinstance(raw, dict):
        raise InvalidModelOutput("candidate review is not a JSON object")
    if not isinstance(raw.get("findings"), list):
        raise InvalidModelOutput("candidate review has no findings array")
    findings: list[Finding] = []
    for item in raw["findings"]:
        finding = _finding(item, f"F{len(findings) + 1}")
        if finding is not None:
            findings.append(finding)
    findings.sort(key=lambda f: severity_rank(f.severity))
    verdict = raw.get("verdict")
    verdict = (
        _LEGACY_VERDICTS.get(verdict, verdict) if isinstance(verdict, str) else verdict
    )
    return CandidateReview(
        premise=_text(raw.get("premise")),
        verdict=verdict if verdict in VERDICTS else "changes-needed",
        escalations=tuple(
            _clip(item, MAX_TITLE * 4) for item in _strings(raw.get("escalations"))
        )[:MAX_ESCALATIONS],
        debt_added=_strings(raw.get("debtAdded")),
        debt_removed=_strings(raw.get("debtRemoved")),
        dead_code=_strings(raw.get("deadCode")),
        not_verified=_strings(raw.get("notVerified")),
        findings=tuple(findings[:MAX_FINDINGS]),
        prior_findings=tuple(
            outcome
            for outcome in (_prior(item) for item in raw.get("priorFindings") or ())
            if outcome is not None
        ),
    )


def normalize_verification(raw: Any) -> Verification:
    if not isinstance(raw, dict) or not isinstance(raw.get("refuted"), bool):
        raise InvalidModelOutput("verification has no refuted flag")
    return Verification(
        refuted=raw["refuted"],
        reason=_text(raw.get("reason")),
        evidence=_strings(raw.get("evidence")),
    )


# -- a repository's production-example standard (rules.<repo>.lender_check) --


@dataclass(frozen=True)
class RepoRulesResult:
    kept: tuple[Finding, ...]
    #: Published: findings that could not be grounded in a production lender.
    not_verified: tuple[str, ...]
    #: Not published: findings that only reproduce on a test lender.
    dropped: tuple[dict[str, str], ...]


def apply_repo_rules(
    check: LenderCheck | None, findings: tuple[Finding, ...]
) -> RepoRulesResult:
    """The repository's configured ``lender_check``: findings in its
    categories need a real production ``Lender > credit box``; a finding
    that only reproduces on a test lender is dropped. A ``gated`` finding
    is kept as is. No check, no change."""

    if check is None:
        return RepoRulesResult(findings, (), ())
    test_lenders = check.test_pattern()
    kept: list[Finding] = []
    not_verified: list[str] = []
    dropped: list[dict[str, str]] = []
    for finding in findings:
        # A gated finding is a wait on a person, not a defect a lender
        # reproduces: no example grounds it, and dropping it would drop the
        # gate (a Sizer sign-off on a pricing PR).
        if finding.severity == "gated":
            kept.append(finding)
            continue
        example = finding.lender_example or ""
        production = check.names_production(example)
        if test_lenders.search(example) and not production:
            dropped.append(
                {
                    "id": finding.id,
                    "title": finding.title,
                    "reason": "only reproduces on a test lender",
                }
            )
            continue
        if finding.category in check.categories and not production:
            not_verified.append(
                f"{finding.id} not verified: no production Lender > credit box "
                f"example ({finding.title})"
            )
            continue
        kept.append(finding)
    return RepoRulesResult(tuple(kept), tuple(not_verified), tuple(dropped))
