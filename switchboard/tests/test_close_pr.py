"""050 Task 8: `github_pr.close_pr` (spec 2026-11-03-048-050 §6 Start over;
plan Q11), against the fake gh.

Failure modes, written before the code (AGENTS.md):
1. the argv shape varies (an extra flag, the comment split into words);
2. a bad number or slug reaches gh;
3. a gh failure passes silently (it must raise, so the caller warns).
"""

import pytest

from switchboard.core.github import GitHubError
from switchboard.workflow import github_pr as g
from tests.test_github_pr import gh, set_state, state  # noqa: F401  (fixture)


def open_pr(gh_dir, number=4):
    set_state(gh_dir, pr_close=True, prs=[{
        "number": number, "url": f"https://github.com/octo/app/pull/{number}",
        "repo": "octo/app", "state": "OPEN", "isDraft": False,
        "headRefOid": "d" * 40, "author": {"login": "sb-bot"},
        "head": "sb/t_1", "base": "main", "title": "T", "body": "",
    }])  # fmt: skip


async def test_closes_with_the_comment(gh):  # noqa: F811
    auth, gh_dir = gh
    open_pr(gh_dir)
    await g.close_pr(auth, slug="octo/app", number=4,
                     comment="Superseded by  http://sb/tasks/t_2")  # fmt: skip
    s = state(gh_dir)
    assert s["prs"][0]["state"] == "CLOSED"
    assert s["closed_comments"] == [
        {"number": 4, "comment": "Superseded by http://sb/tasks/t_2"}
    ]
    assert s["calls"][-1] == [
        "pr", "close", "4", "--repo=octo/app",
        "--comment=Superseded by http://sb/tasks/t_2",
    ]  # fmt: skip


async def test_bad_input_never_reaches_gh(gh):  # noqa: F811
    auth, gh_dir = gh
    for kw in ({"number": 0}, {"number": True}, {"slug": "octo/app;rm"}):
        args = {"slug": "octo/app", "number": 4, "comment": "x", **kw}
        with pytest.raises(ValueError):
            await g.close_pr(auth, **args)
    assert state(gh_dir)["calls"] == []


async def test_gh_failure_raises(gh):  # noqa: F811
    auth, gh_dir = gh
    open_pr(gh_dir)
    set_state(gh_dir, fail={"close": "error"})
    with pytest.raises(GitHubError):
        await g.close_pr(auth, slug="octo/app", number=4, comment="x")
