"""055 Task 3: Core's review writes, against the fake gh (spec D3, D8).

Failure modes, written before the code (AGENTS.md):
1. a review is posted twice after gh timed out once GitHub had made it;
2. GitHub's 422 for an inline line outside the diff loses the findings
   (the review is not posted at all);
3. a reply lands as a new thread instead of under its root;
4. resolve touches another thread, or fails on a thread already resolved;
5. a bad slug, number or sha reaches gh.
"""

import pytest

from switchboard.review_gh import gh as rg
from tests.test_github_pr import gh, set_state, state  # noqa: F401  (fixture)

SLUG, N, SHA = "octo/app", 12, "c" * 40
MARK = f"<!-- switchboard:review sha={SHA} "


def pr_row(gh_dir, **fail):
    set_state(
        gh_dir, review_writes=True, fail=fail,
        pr_reads={f"{SLUG}#{N}": {
            "number": N, "state": "OPEN", "headRefOid": SHA, "issue_comments": [],
            "review_comments": [], "reviews": [],
        }},
    )  # fmt: skip


def row(gh_dir):
    return state(gh_dir)["pr_reads"][f"{SLUG}#{N}"]


COMMENTS = [
    {"path": "app/a.py", "line": 3, "body": "finding #1 · Important · app/a.py:3 — x"},
    {"path": "app/b.py", "line": 9, "body": "finding #2 · Minor · app/b.py:9 — y"},
]


async def test_post_reply_resolve_round_trip(gh):  # noqa: F811
    auth, gh_dir = gh
    pr_row(gh_dir)
    rid, inline = await rg.post_review(
        auth, SLUG, N, sha=SHA, body=f"b\n{MARK}round=1 -->", comments=COMMENTS,
        marker=MARK,
    )  # fmt: skip
    assert inline is True
    r = row(gh_dir)
    assert [x["gh_id"] for x in r["reviews"]] == [rid]
    roots = [c["gh_id"] for c in r["review_comments"]]
    assert len(roots) == 2
    cid = await rg.reply(auth, SLUG, N, roots[1], "not yet")
    assert row(gh_dir)["review_comments"][-1]["in_reply_to"] == roots[1]
    assert cid not in roots
    assert await rg.resolve_thread(auth, SLUG, N, roots[0]) is True
    threads = state(gh_dir)["review_threads"][f"{SLUG}#{N}"]
    assert [t["isResolved"] for t in threads] == [True, False]
    assert await rg.resolve_thread(auth, SLUG, N, roots[0]) is True  # already
    assert await rg.resolve_thread(auth, SLUG, N, 1) is False
    await rg.issue_comment(auth, SLUG, N, "finding #3 · operator · general — z")
    assert row(gh_dir)["issue_comments"][-1]["body"].startswith("finding #3")


async def test_timeout_after_post_is_reconciled_not_reposted(gh):  # noqa: F811
    auth, gh_dir = gh
    pr_row(gh_dir, review_post="timeout_after_post")
    rid, _ = await rg.post_review(
        auth, SLUG, N, sha=SHA, body=f"b\n{MARK}round=1 -->", comments=[],
        marker=MARK, timeout=2,
    )  # fmt: skip
    assert [x["gh_id"] for x in row(gh_dir)["reviews"]] == [rid]
    posts = [c for c in state(gh_dir)["review_calls"] if c[0] == "review"]
    assert len(posts) == 1


async def test_422_inline_retries_body_only(gh):  # noqa: F811
    auth, gh_dir = gh
    pr_row(gh_dir, review_post="422_inline")
    rid, inline = await rg.post_review(
        auth, SLUG, N, sha=SHA, body="all findings listed", comments=COMMENTS,
        marker=MARK,
    )  # fmt: skip
    assert inline is False
    r = row(gh_dir)
    assert [x["gh_id"] for x in r["reviews"]] == [rid] and r["review_comments"] == []


async def test_error_raises_and_bad_input_never_reaches_gh(gh):  # noqa: F811
    from switchboard.core.github import GitHubError

    auth, gh_dir = gh
    pr_row(gh_dir, review_post="error")
    with pytest.raises(GitHubError):
        await rg.post_review(auth, SLUG, N, sha=SHA, body="b", comments=[],
                             marker=MARK)  # fmt: skip
    before = len(state(gh_dir)["calls"])
    for kw in ({"sha": "x"}, {"number": 0}, {"slug": "octo/app;rm"}):
        args = {"slug": SLUG, "number": N, "sha": SHA, **kw}
        with pytest.raises(ValueError):
            await rg.post_review(auth, args["slug"], args["number"], sha=args["sha"],
                                 body="b", comments=[], marker=MARK)  # fmt: skip
    assert len(state(gh_dir)["calls"]) == before
