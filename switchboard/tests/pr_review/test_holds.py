"""A Not verified item marked ``Holds:`` keeps the PR from merge-ready.

jo-loans #5469 round 2: the model held the verdict for a rollout item it
could not check, and the deterministic status overrode it to merge-ready
because nothing read Not verified (ONE-1903 and #4614 are the same miss).
"""

from __future__ import annotations

from switchboard.pr_review.findings import Finding
from switchboard.pr_review.status import UnverifiedBlocking, final_status, holds_verdict

HOLD = "Holds: deploy-to-script window on the lenders the script backfills"
PLAIN = "Whether prod has any config matching formulas.box*"


def finding(severity: str) -> Finding:
    return Finding(
        id="F1",
        severity=severity,
        category="correctness",
        title="t",
        body="b",
        path=None,
        line=None,
        evidence=("e",),
        fix="f",
    )


def status(
    *,
    not_verified: tuple[str, ...] = (),
    findings: tuple[Finding, ...] = (),
    escalations: tuple[str, ...] = (),
    unverified_blocking: tuple[UnverifiedBlocking, ...] = (),
    model_verdict: str = "merge-ready",
) -> tuple[str, tuple[str, ...]]:
    return final_status(
        findings=findings,
        model_verdict=model_verdict,
        not_verified=not_verified,
        cost_known=True,
        unverified_blocking=unverified_blocking,
        closure_unavailable=False,
        escalations=escalations,
    )


def test_a_holding_item_needs_a_human() -> None:
    result, reasons = status(not_verified=(HOLD,), model_verdict="needs-human")
    assert result == "needs-human"
    assert any("hold the verdict" in r for r in reasons)


def test_a_plain_not_verified_item_does_not_hold() -> None:
    assert status(not_verified=(PLAIN,))[0] == "merge-ready"


def test_the_prefix_ignores_case_and_leading_space() -> None:
    assert holds_verdict("  holds: x")
    assert not holds_verdict("It holds: x")


def test_a_blocking_finding_still_requests_changes() -> None:
    result, _ = status(not_verified=(HOLD,), findings=(finding("blocking"),))
    assert result == "needs-changes"


def test_an_unverified_blocking_candidate_stays_incomplete() -> None:
    pending = UnverifiedBlocking(id="F2", reason="verification cap", title="t")
    result, _ = status(not_verified=(HOLD,), unverified_blocking=(pending,))
    assert result == "incomplete"


def test_non_blocking_findings_with_a_hold_need_a_human() -> None:
    result, _ = status(not_verified=(PLAIN, HOLD), findings=(finding("non-blocking"),))
    assert result == "needs-human"


def test_replay_implies_a_full_forced_dry_run() -> None:
    import argparse

    from switchboard.pr_review.cli import apply_replay

    args = argparse.Namespace(replay=True, dry_run=False, force=False, full=False)
    apply_replay(args)
    assert (args.dry_run, args.force, args.full) == (True, True, True)
    plain = argparse.Namespace(replay=False, dry_run=False, force=False, full=False)
    apply_replay(plain)
    assert (plain.dry_run, plain.force, plain.full) == (False, False, False)
