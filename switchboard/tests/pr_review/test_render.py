from __future__ import annotations

from switchboard.pr_review.findings import Finding
from switchboard.pr_review.github import ChangedFile, PrRef, PullRequest
from switchboard.pr_review.markers import AGENT_MARKERS, WRITE_MARKER, is_agent_body
from switchboard.pr_review.render import (
    ReviewView,
    comment_marker,
    commentable_lines,
    head_marker,
    parse_head_marker,
    render_review,
)

HEAD = "a" * 40
PATCH = "@@ -1,2 +1,3 @@\n a\n+b\n c\n"


def finding(path: str | None = "src/a.ts", line: int | None = 2) -> Finding:
    return Finding(
        id="F1",
        severity="blocking",
        category="correctness",
        title="t",
        body="b",
        path=path,
        line=line,
        evidence=("src/a.ts:2",),
        fix="f",
    )


def view(*findings: Finding) -> ReviewView:
    return ReviewView(
        premise="p",
        final_status="changes-needed",
        status_reasons=(),
        escalations=(),
        escalate_to=(),
        findings=findings,
        not_verified=(),
        debt_added=(),
        debt_removed=(),
        dead_code=(),
        reviewed_lines=3,
        passes=(),
        refuted=0,
        usage_line="u",
    )


def draft(*findings: Finding):
    pr = PullRequest(
        PrRef("o", "r", 1), "t", "b", "au", HEAD, "b" * 40, "feat", "main", "open"
    )
    files = (ChangedFile("src/a.ts", "modified", PATCH),)
    return render_review(
        view=view(*findings),
        pr=pr,
        files=files,
        requester="req",
        poster="poster",
        release="abc123",
        profile_id="prof",
    )


def test_commentable_lines_are_added_and_context() -> None:
    assert commentable_lines(PATCH) == {1, 2, 3}


def test_render_writes_switchboard_marker() -> None:
    result = draft(finding())
    assert WRITE_MARKER == "switchboard-pr-review"
    assert f"<!-- {WRITE_MARKER} sha={HEAD} release=abc123 -->" in result.body
    assert f"<!-- {WRITE_MARKER} finding=F1 -->" in result.comments[0]["body"]
    assert "harness-pr-review" not in result.body
    assert is_agent_body(result.body) and is_agent_body(result.comments[0]["body"])


def test_an_unanchorable_finding_goes_to_the_body() -> None:
    result = draft(finding(line=99))
    assert result.inline_count == 0
    assert "F1" in result.body


def test_head_marker_round_trips_and_reads_the_old_name() -> None:
    assert parse_head_marker(head_marker(HEAD, "abc")) == (HEAD, "abc")
    old = f"<!-- harness-pr-review sha={HEAD} release=abc -->"
    assert parse_head_marker(old) == (HEAD, "abc")
    assert parse_head_marker("no marker") is None
    assert comment_marker("F2") == f"<!-- {WRITE_MARKER} finding=F2 -->"
    assert "harness-pr-review" in AGENT_MARKERS


def test_body_names_the_product_switchboard() -> None:
    body = draft(finding()).body
    assert "Switchboard PR review" in body
    assert "Harness PR review" not in body
