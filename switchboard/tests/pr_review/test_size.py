"""Size never decides a PR review: no split finding, no split status.

An oversized PR is reviewed seam by seam (the prompt still says so) and
judged on its findings like any other.
"""

from __future__ import annotations

from switchboard.pr_review.findings import VERDICTS, Finding
from switchboard.pr_review.status import final_status
from switchboard.pr_review.triage import OVERSIZED_LINES, DiffFile, Triage, triage


def oversized() -> Triage:
    files = (
        DiffFile("apps/web/src/a.ts", OVERSIZED_LINES, 0),
        DiffFile("packages/db/src/b.ts", 500, 0),
    )
    t = triage(files=files, title="feat: document splitting")
    assert t.oversized
    return t


def blocking() -> Finding:
    return Finding(
        id="F1",
        severity="blocking",
        category="correctness",
        title="t",
        body="b",
        path=None,
        line=None,
        evidence=("e",),
        fix="f",
    )


def status(
    findings: tuple[Finding, ...] | list[Finding] = (),
) -> tuple[str, tuple[str, ...]]:
    return final_status(
        findings=tuple(findings),
        model_verdict="merge-ready",
        not_verified=(),
        cost_known=True,
        unverified_blocking=(),
        closure_unavailable=False,
    )


def test_an_oversized_pr_is_triaged_oversized() -> None:
    # gate_findings (the "no split finding" half) lives in pipeline.py.
    assert oversized().oversized


def test_no_blocking_finding_is_merge_ready_whatever_the_size() -> None:
    assert status() == ("merge-ready", ())


def test_a_blocking_finding_needs_changes() -> None:
    assert status([blocking()])[0] == "needs-changes"


def test_the_model_cannot_return_a_split_verdict() -> None:
    assert "needs-split" not in VERDICTS
