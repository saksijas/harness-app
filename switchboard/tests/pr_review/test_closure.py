from __future__ import annotations

from typing import Any

from switchboard.pr_review.closure import (
    ClosureInputs,
    ClosureReview,
    PrComment,
    ReviewThread,
    closure_audit,
    parse_closure_inputs,
)
from switchboard.pr_review.markers import marker_line

SHA = "a" * 40


def comment(author: str, body: str, at: str = "2026-01-01T00:00:00Z") -> PrComment:
    return PrComment(author, "human", body, at)


def node(login: str, body: str, field: str = "createdAt") -> dict[str, Any]:
    return {
        "author": {"login": login, "__typename": "User"},
        field: "2026-01-01T00:00:00Z",
        "body": body,
    }


def page(nodes: list[dict[str, Any]]) -> dict[str, Any]:
    return {"pageInfo": {"hasNextPage": False}, "nodes": nodes}


def graphql(thread_body: str) -> dict[str, Any]:
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    "author": {"login": "pr-author", "__typename": "User"},
                    "comments": page([]),
                    "reviews": page([]),
                    "reviewThreads": page(
                        [
                            {
                                "path": "src/a.ts",
                                "line": 3,
                                "isResolved": False,
                                "isOutdated": False,
                                "comments": page([node("operator", thread_body)]),
                            }
                        ]
                    ),
                }
            }
        }
    }


def audit(inputs: ClosureInputs):
    return closure_audit(inputs, author="pr-author", is_reachable=lambda _sha: True)


def test_an_open_human_thread_is_listed() -> None:
    inputs = ClosureInputs(
        (ReviewThread("a.ts", 1, False, False, (comment("rev", "please fix"),)),),
        (),
        (),
        False,
    )
    result = audit(inputs)
    assert [i.author for i in result.open_threads] == ["rev"]


def test_closure_treats_harness_marker_as_agent() -> None:
    body = f"finding\n\n<!-- harness-pr-review finding=F1 -->\n{SHA}"
    parsed = parse_closure_inputs(graphql(body)["data"])
    assert parsed.threads[0].comments[0].actor_type == "agent"
    result = audit(parsed)
    assert result.open_threads == []
    assert result.do_not_merge == []
    assert [i.actor_type for i in result.agent_threads] == ["agent"]


def test_closure_treats_switchboard_marker_as_agent() -> None:
    parsed = parse_closure_inputs(graphql(f"x\n{marker_line(SHA, 'abc123')}")["data"])
    assert parsed.threads[0].comments[0].actor_type == "agent"
    assert audit(parsed).open_threads == []


def test_a_review_body_with_the_marker_is_the_agent() -> None:
    review = ClosureReview(
        "operator",
        "agent",
        marker_line(SHA, "r1"),
        "2026-01-01T00:00:00Z",
        "CHANGES_REQUESTED",
    )
    result = audit(ClosureInputs((), (), (review,), False))
    assert result.changes_requested == []


# jo-loans#4710: a heads-up posted to every open PR. "before merging `main`
# into this branch" is about updating the branch, not about merging the PR.
HEADS_UP = (
    "**Heads-up: platform previews now share one Postgres (#4409, merged "
    "2026-11-04)**\n\n**To keep this preview's data**, dump its database "
    "(`pg_dump`) before merging `main` into this branch, or hold off on "
    "merging `main` until you're done with it."
)


def _stops(body: str) -> list[str]:
    inputs = ClosureInputs(
        (), (PrComment("unclerom", "human", body, "2026-11-04T05:24:30Z"),), (), False
    )
    return [item.author for item in audit(inputs).do_not_merge]


def test_merging_main_into_the_branch_is_not_a_merge_stop() -> None:
    assert _stops(HEADS_UP) == []
    assert _stops("Rebase before merging the latest main into your branch.") == []


def test_real_merge_stops_still_block() -> None:
    for body in (
        "Please do not merge until the backfill has run.",
        "Run the backfill before merging.",
        "Run the backfill before merging into main.",
        "Run the backfill before merging this into main.",
        "Run the backfill before merging the PR into main.",
        "Not safe to merge yet.",
    ):
        assert _stops(body) == ["unclerom"], body
