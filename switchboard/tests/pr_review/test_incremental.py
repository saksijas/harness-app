"""The pure parts of the incremental re-review: when a review must be full,
what a carried verification needs, and how prior findings are read."""

from __future__ import annotations

import json
from typing import Any

from switchboard.pr_review.findings import Finding, normalize_candidates
from switchboard.pr_review.rereview import (
    PriorReview,
    carry_over,
    evidence_files,
    full_reason,
    knowledge_key,
)
from switchboard.pr_review.workspace import PriorDelta

# -- when a review must be full ---------------------------------------------------


def test_full_reasons() -> None:
    key = knowledge_key("p1", "r1")
    previous = {
        "prompts_hash": "p1",
        "coverage_json": json.dumps({"knowledge_key": key}),
    }
    assert full_reason(scope="auto", previous=previous, key=key) is None
    assert full_reason(scope="full", previous=previous, key=key) == (
        "a full review was asked for"
    )
    assert full_reason(scope="auto", previous=None, key=key) == (
        "first review of this PR"
    )
    changed = knowledge_key("p1", "r2")
    assert "knowledge changed" in str(
        full_reason(scope="auto", previous=previous, key=changed)
    )
    # A review from before scope was recorded: its prompts hash decides.
    legacy = {"prompts_hash": "p1", "coverage_json": "{}"}
    assert full_reason(scope="auto", previous=legacy, key=key) is None
    assert full_reason(
        scope="auto", previous={**legacy, "prompts_hash": "p0"}, key=key
    ) == ("the review knowledge changed since the previous review")


# -- carrying a still-open finding's verification ---------------------------------


def finding(**overrides: Any) -> Finding:
    base: dict[str, Any] = {
        "id": "F1",
        "severity": "blocking",
        "category": "pricing",
        "title": "t",
        "body": "b",
        "path": "src/a.ts",
        "line": 1,
        "evidence": ("src/a.ts:1 returns 2", "`packages/x/y.ts:4` reads it"),
        "fix": "f",
        "verification": ("src/a.ts:1",),
    }
    return Finding(**{**base, **overrides})


def prior(changed: tuple[str, ...]) -> PriorReview:
    return PriorReview(
        run_id="prrun-1",
        head_sha="a" * 40,
        url=None,
        final_status="changes-needed",
        findings=(finding(),),
        delta=PriorDelta(
            prior_head="a" * 40,
            prior_merge_base="b" * 40,
            changed_files=changed,
            changed_skipped=(),
            unchanged_files=(),
            diff_path=None,
            linear=True,
            base_moved=False,
        ),
    )


def test_evidence_files_reads_paths_from_steps() -> None:
    assert evidence_files(finding()) == {"src/a.ts", "packages/x/y.ts"}


def test_carry_over_needs_every_cited_file_unchanged() -> None:
    raised = finding(id="F3", prior_id="F1", verification=())
    kept = carry_over(raised, prior(("src/other.ts",)))
    assert kept is not None
    assert kept.verification == ("src/a.ts:1",) and kept.carried_from == "a" * 40
    assert carry_over(raised, prior(("packages/x/y.ts",))) is None
    assert carry_over(finding(prior_id=None), prior(())) is None
    assert carry_over(finding(prior_id="F9"), prior(())) is None


def test_prior_findings_are_read_from_the_model_output() -> None:
    review = normalize_candidates(
        {
            "premise": "p",
            "verdict": "changes-needed",
            "findings": [
                {
                    "priorId": "F1",
                    "summaryPlain": "s",
                    "severity": "blocking",
                    "category": "pricing",
                    "title": "t",
                    "body": "b",
                    "path": "src/a.ts",
                    "line": 1,
                    "evidence": ["src/a.ts:1"],
                    "fix": "f",
                    "lenderExample": None,
                }
            ],
            "priorFindings": [
                {"id": "F1", "status": "still-open", "note": "n", "evidence": []},
                {"id": "F2", "status": "resolved", "note": "", "evidence": ["x:1"]},
                {"id": "F3", "status": "fixed-ish", "note": "", "evidence": []},
            ],
        }
    )
    assert review.findings[0].prior_id == "F1"
    assert [(o.id, o.status) for o in review.prior_findings] == [
        ("F1", "still-open"),
        ("F2", "resolved"),
    ]
