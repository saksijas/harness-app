"""Stages 0-5: triage, one candidate review, then adversarial verification.

Ported from reviewer-agent ``src/agent/pipeline.ts`` (dcd38b2). Stage 0 and
the size and docs gates are deterministic. Stages 1-4 run as one reviewer
session. Stage 5 verifies each candidate in its own session, which tries to
refute it; only survivors are published.

Limits are enforced, not advisory: a wall-clock deadline for the whole
review, a turn limit per call, and a stop on unknown usage. Past any of
them, the remaining candidates go under *Not verified* -- never published
as findings.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from switchboard import review_postfilter  # 080
from switchboard.pr_review.config import (
    ExecutionProfile,
    LimitsConfig,
    RepoRules,
)
from switchboard.pr_review.findings import (
    CANDIDATE_SCHEMA,
    VERIFICATION_SCHEMA,
    Finding,
    InvalidModelOutput,
    PriorOutcome,
    apply_repo_rules,
    normalize_candidates,
    normalize_verification,
    severity_rank,
)
from switchboard.pr_review.github import PullRequest
from switchboard.pr_review.knowledge import Knowledge
from switchboard.pr_review.prompts import review_prompt, verify_prompt
from switchboard.pr_review.rereview import PriorReview, carry_over
from switchboard.pr_review.sessions import (
    Session,
    SessionFailed,
    SessionInput,
    SessionOutput,
    Usage,
    UsageLimited,
)
from switchboard.pr_review.status import UnverifiedBlocking
from switchboard.pr_review.triage import (
    DOCS_LABEL_CODE_LINES,
    Triage,
    parse_numstat,
    triage,
)
from switchboard.pr_review.workspace import Checkout

#: A verifier call never gets more than this, whatever time is left.
VERIFY_TIMEOUT_SECONDS = 10 * 60
#: Seconds reserved at the end for closure, render and posting.
TAIL_RESERVE_SECONDS = 60


class ReviewerFailed(Exception):
    """The reviewer call failed; the review cannot continue.
    ``unavailable`` when every login was at its usage limit."""

    def __init__(
        self, message: str, calls: list[CallRecord], *, unavailable: bool = False
    ) -> None:
        super().__init__(message)
        self.calls = calls
        self.unavailable = unavailable


@dataclass
class CallRecord:
    role: str
    provider: str
    account: str | None
    model: str
    resolved_model: str | None
    finding_id: str | None
    outcome: str
    duration_ms: int
    usage: Usage
    detail: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "provider": self.provider,
            "account": self.account,
            "model": self.model,
            "resolved_model": self.resolved_model,
            "finding_id": self.finding_id,
            "outcome": self.outcome,
            "duration_ms": self.duration_ms,
            "usage": self.usage.to_json(),
            "detail": self.detail,
        }


@dataclass
class PipelineResult:
    triage: Triage
    premise: str
    model_verdict: str
    #: The reviewer's escalation triggers (unverified: a false one costs a
    #: COMMENT instead of a verdict, never a missed defect).
    escalations: tuple[str, ...]
    findings: list[Finding]
    dropped: list[dict[str, str]]
    not_verified: list[str]
    unverified_blocking: list[UnverifiedBlocking]
    debt_added: tuple[str, ...]
    debt_removed: tuple[str, ...]
    dead_code: tuple[str, ...]
    calls: list[CallRecord] = field(default_factory=list)
    #: An incremental re-review: each previous finding's fate at this head.
    prior_outcomes: tuple[PriorOutcome, ...] = ()
    #: Still-open findings whose earlier verification stood (no verifier call).
    carried: tuple[str, ...] = ()

    @property
    def usage_known(self) -> bool:
        return all(call.usage.known for call in self.calls)

    @property
    def cost_usd(self) -> float:
        return sum(call.usage.cost_usd or 0.0 for call in self.calls)


def gate_findings(t: Triage) -> list[Finding]:
    out: list[Finding] = []
    if t.docs_label_with_code:
        out.append(
            Finding(
                id="S2",
                severity="non-blocking",
                category="scope",
                title="Titled as docs/spec but carries code. Reviewed as code.",
                body=(
                    "The title reads as documentation, but more than "
                    f"{DOCS_LABEL_CODE_LINES} non-docs lines changed. Reviewers who "
                    "trust "
                    "the title skip the code."
                ),
                path=None,
                line=None,
                evidence=(
                    "title matches docs/spec/plan; non-docs reviewed lines exceed the "
                    "threshold",
                ),
                fix=(
                    "Retitle the PR to describe the code change, or split the docs "
                    "from the code."
                ),
            )
        )
    return out


# 080 (spec 2026-11-12-080): control-center's post-filter rules 077 lacked.
def _filter_drop(f: Finding, reason: str) -> dict[str, str]:
    return {
        "id": f.id,
        "title": f.title,
        "reason": reason,
        "source": "post-filter",
        "category": f.category,
        "severity": f.severity,
    }


def pre_filter(
    findings: tuple[Finding, ...], changed: frozenset[str]
) -> tuple[tuple[Finding, ...], list[dict[str, str]]]:
    """(kept, dropped): a non-blocking finding titled as a nit dropped; a
    path-less finding anchored at its first evidence step's ``file:line``
    when that file is one the PR changed. Never adds or rewrites text."""

    dropped: list[dict[str, str]] = []
    kept: list[Finding] = []
    for f in findings:
        if review_postfilter.is_nit(f.title, severe=f.severity == "blocking"):
            dropped.append(_filter_drop(f, "nit"))
            continue
        if f.path is None and f.evidence:
            at = review_postfilter.anchor_of(f.evidence[0], changed)
            if at is not None:
                f = replace(f, path=at[0], line=at[1])
        kept.append(f)
    return tuple(kept), dropped


def dedupe_findings(
    findings: tuple[Finding, ...],
) -> tuple[tuple[Finding, ...], list[dict[str, str]]]:
    """(kept, dropped): duplicates dropped, the blocking one (then the one
    with a ``prior_id``) kept. Runs after the repository rules, so a twin a
    rule would drop never outlives the one it would keep."""

    kept, removed = review_postfilter.dedupe(
        findings,
        title=lambda f: f.title,
        where=lambda f: f"{f.path}:{f.line or ''}" if f.path else None,
        rank=lambda f: (-severity_rank(f.severity), f.prior_id is not None),
    )
    dropped = [_filter_drop(t, f"duplicate of {s.id}") for t, s in removed]
    return tuple(kept), dropped


# end 080


def _by_id(identifier: str) -> tuple[str, int]:
    head = identifier.rstrip("0123456789")
    tail = identifier[len(head) :]
    return head, int(tail) if tail else 0


def _passed_over(
    role: str, skipped: Any, finding_id: str | None = None
) -> list[CallRecord]:
    """One ``limited`` record per login a call passed over (a usage limit,
    or a login that could not be used) before it ran or gave up."""

    return [
        CallRecord(
            role,
            provider,
            account,
            model,
            None,
            finding_id,
            "limited",
            0,
            Usage(known=True),
            why[:300],
        )
        for provider, account, model, why in skipped or ()
    ]


def run_pipeline(
    *,
    repo_name: str,
    pr: PullRequest,
    checkout: Checkout,
    knowledge: Knowledge,
    profile: ExecutionProfile,
    sessions: Callable[[str], Session],
    limits: LimitsConfig,
    context_files: tuple[Path, ...] = (),
    rules: RepoRules | None = None,
    clock: Callable[[], float] = time.monotonic,
    prior: PriorReview | None = None,
    postfilter: bool = False,  # 080
    wiki: str = "",  # 079: the picked pages' Briefs ('' = none)
) -> PipelineResult:
    """``sessions(role)`` returns the session for ``reviewer``/``verifier``.
    ``rules`` is the repository's configured review rules (domain passes and
    the production-example check; none when ``None``).
    Raises :class:`ReviewerFailed` when the reviewer call itself fails or
    returns unusable output (the worker then retries the whole review); a
    failed verifier call only makes that candidate *not verified*."""

    rules = rules or RepoRules()
    deadline = clock() + limits.max_minutes * 60 - TAIL_RESERVE_SECONDS
    t = triage(
        files=parse_numstat(checkout.numstat), title=pr.title, passes=rules.passes
    )
    calls: list[CallRecord] = []

    reviewer = sessions("reviewer")
    try:
        review = reviewer(
            SessionInput(
                cwd=checkout.dir,
                inputs_dir=checkout.inputs_dir,
                git_dir=checkout.git_dir,
                private_dir=checkout.scratch_dir / "sessions",
                prompt=review_prompt(
                    repo_name=repo_name,
                    pr=pr,
                    checkout=checkout,
                    triage=t,
                    knowledge=knowledge,
                    context_files=context_files,
                    prior=prior,
                    wiki=wiki,  # 079
                ),
                schema=CANDIDATE_SCHEMA,
                model=profile.reviewer.model,
                effort=profile.reviewer.effort,
                timeout_s=max(60.0, deadline - clock()),
                max_turns=limits.max_turns_per_call,
                tools="read",
                label="reviewer",
            )
        )
    except SessionFailed as error:
        skipped = getattr(error, "skipped", None)
        calls.extend(_passed_over("reviewer", skipped))
        if not skipped:
            calls.append(
                CallRecord(
                    "reviewer",
                    reviewer.provider,
                    reviewer.account,
                    profile.reviewer.model,
                    None,
                    None,
                    "failed",
                    0,
                    error.usage or Usage(known=False),
                    str(error)[:300],
                )
            )
        raise ReviewerFailed(
            str(error),
            calls,
            unavailable=isinstance(error, UsageLimited) and bool(skipped),
        ) from error
    calls.extend(_passed_over("reviewer", review.skipped))
    calls.append(
        CallRecord(
            "reviewer",
            review.provider or reviewer.provider,
            review.account,
            review.model or profile.reviewer.model,
            review.resolved_model,
            None,
            "ok",
            review.duration_ms,
            review.usage,
        )
    )
    try:
        candidates = normalize_candidates(review.raw)
    except InvalidModelOutput as error:
        raise ReviewerFailed(f"reviewer output invalid: {error}", calls) from error
    lender = rules.lender_check
    known_prior = {f.id for f in prior.findings} if prior else set()
    outcomes = tuple(o for o in candidates.prior_findings if o.id in known_prior)
    linked = tuple(
        f if f.prior_id in known_prior else replace(f, prior_id=None)
        for f in candidates.findings
    )
    filtered: list[dict[str, str]] = []  # 080
    if postfilter:
        changed = frozenset(f.path for f in t.files)
        linked, filtered = pre_filter(linked, changed)
    rules_result = apply_repo_rules(lender, linked)
    if postfilter:  # 080: dedupe what the rules kept, before the verifiers
        deduped, twins = dedupe_findings(rules_result.kept)
        rules_result = replace(rules_result, kept=deduped)
        filtered = sorted([*filtered, *twins], key=lambda item: _by_id(item["id"]))
    carried: list[Finding] = []
    fresh: list[Finding] = []
    for finding in rules_result.kept:
        kept_over = carry_over(finding, prior) if prior else None
        (carried if kept_over is not None else fresh).append(kept_over or finding)
    kept = fresh
    to_verify = kept[: limits.max_verified_findings]
    over_cap = kept[limits.max_verified_findings :]

    per_finding: list[tuple[str, str]] = []
    unverified_blocking: list[UnverifiedBlocking] = []
    verifier_dropped: list[dict[str, str]] = []
    verified: list[Finding] = []
    stop = {"unknown": not review.usage.known}

    def not_verified(finding: Finding, reason: str, detail: str | None = None) -> None:
        text = f"{finding.id} not verified ({detail or reason}): {finding.title}"
        per_finding.append((finding.id, text))
        if finding.severity == "blocking":
            unverified_blocking.append(
                UnverifiedBlocking(finding.id, reason, finding.title)
            )

    for finding in over_cap:
        not_verified(finding, "verification cap")

    verifier = sessions("verifier")

    def verify(
        finding: Finding,
    ) -> tuple[Finding, SessionOutput | None, str | None, str]:
        remaining = deadline - clock()
        if remaining <= 30:
            return finding, None, "deadline", "deadline"
        if stop["unknown"]:
            return finding, None, "usage unknown", "usage unknown"
        try:
            output = verifier(
                SessionInput(
                    cwd=checkout.dir,
                    inputs_dir=checkout.inputs_dir,
                    git_dir=checkout.git_dir,
                    private_dir=checkout.scratch_dir / "sessions",
                    prompt=verify_prompt(
                        repo_name=repo_name,
                        pr=pr,
                        checkout=checkout,
                        finding=finding,
                        lender=lender,
                        checklist=knowledge.repo_checklist,
                    ),
                    schema=VERIFICATION_SCHEMA,
                    model=profile.verifier.model,
                    effort=profile.verifier.effort,
                    timeout_s=min(remaining, VERIFY_TIMEOUT_SECONDS),
                    max_turns=limits.max_turns_per_call,
                    tools="read",
                    label=f"verify-{finding.id}",
                )
            )
        except SessionFailed as error:
            usage = error.usage or Usage(known=False)
            skipped = getattr(error, "skipped", None)
            if not usage.known or skipped:
                # Unknown usage, or every login at its limit: stop verifying.
                stop["unknown"] = True
            calls.extend(_passed_over("verifier", skipped, finding.id))
            if skipped:
                return (
                    finding,
                    None,
                    "verifier failed",
                    f"verifier failed: {str(error)[:200]}",
                )
            calls.append(
                CallRecord(
                    "verifier",
                    verifier.provider,
                    verifier.account,
                    profile.verifier.model,
                    None,
                    finding.id,
                    "failed",
                    0,
                    usage,
                    str(error)[:300],
                )
            )
            return (
                finding,
                None,
                "verifier failed",
                f"verifier failed: {str(error)[:200]}",
            )
        if not output.usage.known:
            stop["unknown"] = True
        calls.extend(_passed_over("verifier", output.skipped, finding.id))
        calls.append(
            CallRecord(
                "verifier",
                output.provider or verifier.provider,
                output.account,
                output.model or profile.verifier.model,
                output.resolved_model,
                finding.id,
                "ok",
                output.duration_ms,
                output.usage,
            )
        )
        return finding, output, None, ""

    with ThreadPoolExecutor(max_workers=limits.verify_concurrency) as pool:
        results = list(pool.map(verify, to_verify))
    for finding, output, reason, detail in results:
        if output is None:
            not_verified(finding, reason or "verifier failed", detail or None)
            continue
        try:
            verdict = normalize_verification(output.raw)
        except InvalidModelOutput as error:
            not_verified(
                finding, "verifier failed", f"verifier output invalid: {error}"
            )
            continue
        if verdict.refuted:
            verifier_dropped.append(
                {
                    "id": finding.id,
                    "title": finding.title,
                    "reason": verdict.reason,
                    "source": "verifier",
                    # For ``pr-review learn``: which kinds of candidate the
                    # verifier keeps refuting.
                    "category": finding.category,
                    "severity": finding.severity,
                }
            )
        else:
            verified.append(finding.verified_by(verdict.evidence))

    verified.extend(carried)
    per_finding.sort(key=lambda item: _by_id(item[0]))
    unverified_blocking.sort(key=lambda item: _by_id(item.id))
    verifier_dropped.sort(key=lambda item: _by_id(item["id"]))
    verified.sort(key=lambda f: (severity_rank(f.severity), _by_id(f.id)))
    # Verifier calls finish in any order; the record does not depend on it.
    calls.sort(key=lambda c: (c.role != "reviewer", _by_id(c.finding_id or "")))
    return PipelineResult(
        triage=t,
        premise=candidates.premise,
        model_verdict=candidates.verdict,
        escalations=candidates.escalations,
        findings=[*gate_findings(t), *verified],
        dropped=[
            *filtered,  # 080
            *({**item, "source": "repo-rule"} for item in rules_result.dropped),
            *verifier_dropped,
        ],
        not_verified=[
            *candidates.not_verified,
            *rules_result.not_verified,
            *(text for _id, text in per_finding),
        ],
        unverified_blocking=unverified_blocking,
        debt_added=candidates.debt_added,
        debt_removed=candidates.debt_removed,
        dead_code=candidates.dead_code,
        calls=calls,
        prior_outcomes=outcomes,
        carried=tuple(f.id for f in carried),
    )
