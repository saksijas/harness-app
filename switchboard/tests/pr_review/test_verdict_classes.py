"""Protected verdict classes: the review never approves security, migration,
money-path or binding-widening work, but a confirmed blocking finding still
requests changes on it (a design escalation, by contrast, outranks blocking).
"""

from __future__ import annotations

from switchboard.pr_review.findings import Finding
from switchboard.pr_review.render import ReviewView, _escalation_section
from switchboard.pr_review.status import final_status, is_verdict_class

MONEY = (
    "Verdict class: money path. Changes cash to close on saved offers; verdict: @owner."
)
DESIGN = "A new visual pattern: OptionCard on the Sponsor card."


def blocking() -> Finding:
    return Finding(
        id="F1",
        severity="blocking",
        category="pricing",
        title="t",
        body="b",
        path=None,
        line=None,
        evidence=("e",),
        fix="f",
    )


def status(
    *,
    findings: tuple[Finding, ...] = (),
    escalations: tuple[str, ...] = (),
    incomplete: bool = False,
) -> tuple[str, tuple[str, ...]]:
    return final_status(
        findings=findings,
        model_verdict="merge-ready",
        not_verified=(),
        cost_known=True,
        unverified_blocking=(),
        closure_unavailable=incomplete,
        escalations=escalations,
    )


def view(final: str, escalations: tuple[str, ...]) -> ReviewView:
    return ReviewView(
        premise="p",
        final_status=final,
        status_reasons=(),
        escalations=escalations,
        escalate_to=("design-lead",),
        findings=(),
        not_verified=(),
        debt_added=(),
        debt_removed=(),
        dead_code=(),
        reviewed_lines=1,
        passes=(),
        refuted=0,
        usage_line="",
    )


def test_a_clean_protected_pr_is_not_approved() -> None:
    final, reasons = status(escalations=(MONEY,))
    assert final == "needs-human"
    assert any("protected verdict class" in r for r in reasons)


def test_a_blocking_finding_still_requests_changes_on_a_protected_pr() -> None:
    assert status(findings=(blocking(),), escalations=(MONEY,))[0] == "needs-changes"


def test_a_design_escalation_still_outranks_blocking() -> None:
    assert status(findings=(blocking(),), escalations=(DESIGN,))[0] == "needs-human"
    assert (
        status(findings=(blocking(),), escalations=(DESIGN, MONEY))[0] == "needs-human"
    )


def test_an_unverified_blocking_candidate_stays_incomplete() -> None:
    assert status(escalations=(MONEY,), incomplete=True)[0] == "incomplete"


def test_without_escalations_nothing_changes() -> None:
    assert status() == ("merge-ready", ())
    assert status(findings=(blocking(),))[0] == "needs-changes"


def test_the_prefix_is_matched_loosely() -> None:
    assert is_verdict_class("  verdict CLASS: security. Adds a route.")
    assert not is_verdict_class("A verdict class is mentioned later")


def test_the_body_names_a_verdict_without_the_design_owner() -> None:
    lines = "\n".join(_escalation_section(view("needs-human", (MONEY,))))
    assert "### Needs a named verdict" in lines
    assert "@design-lead" not in lines
    assert "neither approves nor requests changes" not in lines


def test_the_body_says_blocking_findings_stand_when_changes_are_requested() -> None:
    lines = "\n".join(_escalation_section(view("needs-changes", (MONEY,))))
    assert "blocking findings below still stand" in lines


def test_design_and_verdict_sections_both_render() -> None:
    lines = "\n".join(_escalation_section(view("needs-human", (DESIGN, MONEY))))
    assert "### Needs a human" in lines and "@design-lead" in lines
    assert "### Needs a named verdict" in lines
