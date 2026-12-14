"""The calibration brief and token-use tables (ported from Harness
``test_pr_review_incremental.py``, the learning part Task 2 deferred)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard.core.service import Core
from switchboard.pr_review import learning
from switchboard.pr_review.findings import Finding
from switchboard.pr_review.store import PrReviewStore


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


def _finding_json(fid: str, category: str, path: str, prior_id: str | None = None):
    return {
        **finding(
            id=fid,
            category=category,
            path=path,
            evidence=(f"{path}:1",),
            verification=(),
        ).to_json(),
        "prior_id": prior_id,
    }


def seed(core: Core) -> datetime:
    """Three posted runs of one PR: full, then two incremental re-reviews."""

    store = PrReviewStore(core)
    request_id, _ = store.insert_request(
        source="cli", requester="cli:x", repo="o/r", pr_number=7
    )

    def run(
        run_id: str,
        at: str,
        findings: list[dict[str, Any]],
        scope: dict[str, Any],
        dropped: list[dict[str, Any]] = (),  # type: ignore[assignment]
        reviewer_input: int = 1_000_000,
    ) -> None:
        store.finish(
            request_id,
            request_state="posted",
            detail=None,
            effects=[],
            run={
                "run_id": run_id,
                "request_id": request_id,
                "repo": "o/r",
                "pr_number": 7,
                "head_sha": run_id * 4,
                "merge_base": "b" * 40,
                "release_id": "rel",
                "profile_id": "codex",
                "profile_hash": "h",
                "prompts_hash": "p",
                "code_hash": "c",
                "outcome": "posted",
                "final_status": "changes-needed",
                "status_reasons_json": "[]",
                "findings_json": json.dumps(findings),
                "coverage_json": json.dumps(
                    {"review_scope": scope, "dropped": list(dropped)}
                ),
                "calls_json": json.dumps(
                    [
                        {
                            "role": "reviewer",
                            "provider": "codex",
                            "outcome": "ok",
                            "usage": {
                                "input_tokens": reviewer_input,
                                "cached_input_tokens": reviewer_input // 2,
                                "output_tokens": 1000,
                            },
                        }
                    ]
                ),
                "body_markdown": None,
                "github_review_id": None,
                "github_review_url": None,
                "error": None,
                "started_at": at,
                "finished_at": at,
            },
        )

    now = datetime.now(UTC)
    # The three runs fall on one UTC day (usage_rows groups by day) and in the
    # last 24 hours: before 03:00 UTC, the last three hours of yesterday.
    anchor = now if now.hour >= 3 else now.replace(hour=0, minute=0, second=0)
    stamp = [
        (anchor - timedelta(hours=h)).isoformat(timespec="seconds") for h in (3, 2, 1)
    ]
    run(
        "r1",
        stamp[0],
        [
            _finding_json("F1", "pricing", "src/a.ts"),
            _finding_json("F2", "correctness", "src/b.ts"),
        ],
        {"mode": "full", "reason": "first review of this PR"},
        dropped=[
            {"id": "F3", "title": "noise", "source": "verifier", "category": "scope"}
        ],
        reviewer_input=4_000_000,
    )
    run(
        "r2",
        stamp[1],
        [
            _finding_json("F1", "correctness", "src/b.ts", prior_id="F2"),
            # New, in a file that did not change since r1: raised late.
            _finding_json("F2", "test-gap", "src/c.ts"),
        ],
        {
            "mode": "incremental",
            "prior_run_id": "r1",
            "changed_files": ["src/a.ts"],
            "prior_outcomes": [
                {"id": "F1", "status": "resolved", "note": "", "evidence": []},
                {"id": "F2", "status": "still-open", "note": "", "evidence": []},
            ],
            "unreported_prior": [],
        },
        reviewer_input=1_000_000,
    )
    run(
        "r3",
        stamp[2],
        [],
        {
            "mode": "incremental",
            "prior_run_id": "r2",
            "changed_files": ["src/b.ts"],
            "prior_outcomes": [
                {"id": "F1", "status": "obsolete", "note": "the caller scopes it"}
            ],
            "unreported_prior": ["F2"],
        },
        reviewer_input=500_000,
    )
    return now


def test_the_brief_follows_each_finding_through_later_rereviews(core: Core) -> None:
    now = seed(core)
    briefs = learning.build_brief(core.conn, days=1)
    brief = briefs["o/r"]
    stats = brief.categories
    assert (stats["pricing"].published, stats["pricing"].resolved) == (1, 1)
    # Raised as F2, still open as F1 in r2, withdrawn in r3: followed through.
    assert stats["correctness"].published == 1
    assert stats["correctness"].obsolete == 1
    assert brief.withdrawn == [("correctness", "t", 7, "the caller scopes it")]
    assert stats["test-gap"].missed_earlier == 1 and stats["test-gap"].unfollowed == 1
    assert stats["scope"].refuted == 1
    assert brief.unreported_prior == 1
    assert dict(brief.reviews) == {"full": 1, "incremental": 2}
    markdown = learning.brief_markdown(briefs, days=1, now=now.isoformat())
    assert "| pricing | 1 | 1 | 0 | 0 | 0 | 0 | 0 | 100% |" in markdown
    assert "Median reviewer input per review: full 4.00M, incremental 1.00M." in (
        markdown
    )
    assert "**correctness**: 1 of 1 decided findings were withdrawn" in markdown
    assert "**test-gap**: 1 finding(s) raised only on a later round" in markdown
    rows = learning.usage_rows(core.conn, days=1)
    assert {
        (r["scope"], r["input_tokens"], r["cached_input_tokens"]) for r in rows
    } == {
        ("full", 4_000_000, 2_000_000),
        ("incremental", 1_500_000, 750_000),
    }
