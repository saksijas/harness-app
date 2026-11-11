"""071: `merge_lane.classify_merge`, the merge call's answer (spec D5).

The ways it could fail, written first:
1. a timeout, or a 5xx that hides a merge GitHub accepted, reads as a
   refusal (the press stops while the PR lands; or worse, a blind retry);
2. "already in progress" or "Base branch was modified" (they clear by
   themselves) is a refusal;
3. a rate-limit 403 is bounded like a permission 403;
4. a 405 that GitHub means as final is retried;
5. an answer with no status at all is a refusal;
6. a write outside the three allowlisted shapes runs.
"""

import asyncio

import pytest

from switchboard.core.github import CmdResult, GitHubAuth
from switchboard.prwatch import merge_lane
from switchboard.prwatch.merge_lane import Outcome, classify_merge


def res(code: int, err: str = "", timed_out: bool = False) -> CmdResult:
    return CmdResult(code, "", err, timed_out)


@pytest.mark.parametrize(
    ("answer", "want"),
    [
        (res(124, timed_out=True), Outcome("wait")),
        (res(1, "gh: Server Error (HTTP 502)"), Outcome("wait", 502)),
        (res(1, "gh: Gateway Timeout (HTTP 504)"), Outcome("wait", 504)),
        (res(1, "gh: Merge already in progress (HTTP 405)"), Outcome("wait", 405)),
        (res(1, "gh: Base branch was modified. (HTTP 405)"), Outcome("wait", 405)),
        (
            res(1, "gh: API rate limit exceeded for user (HTTP 403)"),
            Outcome("wait", 403),
        ),
        (
            res(1, "gh: You have exceeded a secondary rate limit (HTTP 403)"),
            Outcome("wait", 403),
        ),
        (res(1, "gh: Too Many Requests (HTTP 429)"), Outcome("wait", 429)),
        (res(1, "gh: Head branch was modified. (HTTP 409)"), Outcome("wait", 409)),
        (res(1, "connection reset by peer"), Outcome("wait")),
        (res(1, ""), Outcome("wait")),
        (
            res(1, "gh: Pull Request is not mergeable (HTTP 405)"),
            Outcome("refused", 405),
        ),
        (
            res(1, "gh: Resource not accessible by integration (HTTP 403)"),
            Outcome("bounded", 403),
        ),
        (res(1, "gh: Validation Failed (HTTP 422)"), Outcome("bounded", 422)),
        (res(0), Outcome("sent")),
    ],
)
def test_classify_merge(answer, want):
    assert classify_merge(answer) == want


def test_refused_text_has_no_github_words():
    assert merge_lane.refused_text(405) == "GitHub refused the merge (HTTP 405)."
    assert merge_lane.refused_text(None) == "GitHub refused the merge."


@pytest.mark.parametrize(
    "args",
    [
        ["api", "-X", "PUT", "repos/o/r/pulls/1/merge", "-f", "sha=" + "a" * 40,
         "-f", "merge_method=squash", "-f", "admin=true"],
        ["api", "-X", "DELETE", "repos/o/r/git/refs/heads/main"],
        ["pr", "merge", "1", "--repo", "o/r", "--admin"],
        ["pr", "merge", "1", "--repo", "o/r", "--match-head-commit", "main"],
    ],
)  # fmt: skip
def test_writes_outside_the_allowlist_never_run(args):
    ran: list = []

    async def runner(argv, env, timeout):
        ran.append(argv)
        return res(0)

    auth = GitHubAuth("gh", __import__("pathlib").Path("/nonexistent"))
    with pytest.raises(ValueError):
        asyncio.run(merge_lane._write(auth, args, runner))
    assert ran == []
