"""Protected verdict classes: the review never approves security, migration,
money-path or binding-widening work. They are gates (the merge waits on a
named person), so a confirmed blocking finding still requests changes, and
since the blocking/gated split a design escalation no longer outranks it.
"""

from __future__ import annotations

from switchboard.pr_review.findings import Finding
from switchboard.pr_review.render import ReviewView, _escalation_section
from switchboard.pr_review.status import final_status, gates, is_verdict_class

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
        model_verdict="ready",
        not_verified=(),
        cost_known=True,
        unverified_blocking=(),
        closure_unavailable=incomplete,
        escalations=escalations,
    )


def view(
    final: str,
    escalations: tuple[str, ...],
    findings: tuple[Finding, ...] = (),
    asked: tuple[str, ...] = (),
) -> ReviewView:
    return ReviewView(
        premise="p",
        final_status=final,
        status_reasons=(),
        escalations=escalations,
        escalate_to=("design-lead",),
        gates=gates(
            findings=findings, escalations=escalations, not_verified=(), asked=asked
        ),
        findings=findings,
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
    assert final == "gated"
    assert any("1 gated item(s)" in r for r in reasons)


def test_a_blocking_finding_still_requests_changes_on_a_protected_pr() -> None:
    assert status(findings=(blocking(),), escalations=(MONEY,))[0] == "changes-needed"


def test_blocking_outranks_a_design_escalation() -> None:
    # The author has a commit to make, so the status says so; the design call
    # stays listed under Gated.
    assert status(findings=(blocking(),), escalations=(DESIGN,))[0] == "changes-needed"
    assert status(escalations=(DESIGN,))[0] == "gated"


def test_an_unverified_blocking_candidate_stays_incomplete() -> None:
    assert status(escalations=(MONEY,), incomplete=True)[0] == "incomplete"


def test_without_escalations_nothing_changes() -> None:
    assert status() == ("ready", ())
    assert status(findings=(blocking(),))[0] == "changes-needed"


def test_the_prefix_is_matched_loosely() -> None:
    assert is_verdict_class("  verdict CLASS: security. Adds a route.")
    assert not is_verdict_class("A verdict class is mentioned later")


def test_the_body_lists_each_gate_with_its_kind() -> None:
    lines = "\n".join(_escalation_section(view("gated", (DESIGN, MONEY))))
    assert "### Gated" in lines
    assert "- G1 · Needs a call (**not requested**): A new visual pattern" in lines
    assert (
        "- G2 · Named verdict (**not requested**): Verdict class: money path" in lines
    )
    assert "Design and engineering calls go to design-lead." in lines


def test_the_body_says_blocking_findings_stand_when_changes_are_requested() -> None:
    lines = "\n".join(
        _escalation_section(view("changes-needed", (MONEY,), findings=(blocking(),)))
    )
    assert "blocking findings below still stand" in lines


def test_a_gate_naming_a_requested_reviewer_reads_requested() -> None:
    line = "Verdict class: security. New action. Owner: owner-b."
    lines = "\n".join(_escalation_section(view("gated", (line,), asked=("owner-b",))))
    assert "- G1 · Named verdict (requested): Verdict class: security" in lines


def test_the_design_owner_is_named_without_a_github_mention() -> None:
    # A mention emails the owner and subscribes them to the PR, on every
    # escalated PR. The author asks for the sign-off by requesting a review.
    tagged = "New Button. Merge hold: @design-lead's approval, cc @design-leader."
    lines = "\n".join(_escalation_section(view("gated", (tagged,))))
    assert "@design-lead" not in lines.replace("@design-leader", "")
    assert "Merge hold: design-lead's approval, cc @design-leader." in lines
