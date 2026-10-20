"""Pair Task 10: `verify_pr`, the PR check for design B's `finish`.

The ways this fails, written before the code (each is pinned below):
1. a PR from a fork is accepted;
2. a second open PR on the same branch is accepted;
3. a stale head (the PR is behind the local HEAD) is accepted;
4. a PR of another repository is accepted;
5. gh is asked for a field the allowlist refuses (the field list is pinned
   in the allowlist and includes isCrossRepository);
6. a write reaches gh (the fake records every forbidden command).

Runs on the P2 PR-watcher world's fake gh and the world's real git repo (HEAD).
"""

import asyncio

import pytest

from switchboard.core.github import github_auth
from switchboard.prwatch import gh_reads
from switchboard.workflow.pr_verify import PrCheck, verify_pr
from tests.e2e.m4_harness import git, write_world_artifact
from tests.e2e.p2_harness import P2World

SLUG = "octo/app"
BRANCH = "sb/t_x-a"
URL = "https://github.com/octo/app/pull/{}"


def head(w: P2World) -> str:
    return git("rev-parse", "HEAD", cwd=w.src)


def listed(w: P2World, *rows: tuple[int, str]) -> None:
    """The fake's open-PR list (what `pr list --head` answers from)."""
    w.set_gh(
        prs=[
            {"number": n, "url": URL.format(n), "repo": SLUG, "state": "OPEN",
             "isDraft": False, "headRefOid": "a" * 40, "author": {"login": "sb-bot"},
             "head": h, "base": "main", "title": "", "body": ""}
            for n, h in rows
        ]
    )  # fmt: skip


def check(w: P2World, **over) -> PrCheck:
    args = (
        dict(repo_slug=SLUG, branch=BRANCH, head_sha=head(w), pr_url=URL.format(7))
        | over
    )
    reads = gh_reads.GhReads(github_auth(w.config))
    return asyncio.run(verify_pr(reads, **args))


def pr(w: P2World, number: int = 7, **fields) -> None:
    w.pr_read(
        number,
        **{"headRefName": BRANCH, "headRefOid": head(w), "isDraft": False, **fields},
    )
    listed(w, (number, BRANCH))


def test_verify_scenarios(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        sha = head(w)
        pr(w)
        ok = check(w)
        assert ok == PrCheck(True, None, 7, sha)
        assert check(w, draft=False).ok
        w.record("accepted", ok=ok.ok, number=ok.number, head_is_sha=ok.head_sha == sha)

        problems: dict[str, str | None] = {}

        problems["no_pr"] = check(w, pr_url=URL.format(99)).problem
        assert "no PR at" in problems["no_pr"]
        problems["other_repo"] = check(
            w, pr_url="https://github.com/other/app/pull/7"
        ).problem
        assert "not a PR of" in problems["other_repo"]
        problems["not_a_pr_url"] = check(w, pr_url="https://example.com/x").problem
        assert "not a PR of" in problems["not_a_pr_url"]
        problems["wrong_head"] = check(w, branch="sb/other").problem
        assert problems["wrong_head"] == "head is sb/t_x-a, not sb/other"

        problems["stale"] = check(w, head_sha="b" * 40).problem
        assert "is not HEAD" in problems["stale"] and "push first" in problems["stale"]
        assert not check(w, head_sha="b" * 40).ok

        problems["not_draft"] = check(w, draft=True).problem
        assert problems["not_draft"] == "PR is not a draft"
        pr(w, isDraft=True)
        problems["is_draft"] = check(w, draft=False).problem
        assert problems["is_draft"] == "PR is a draft"
        assert check(w, draft=True).ok and check(w).ok
        pr(w)

        w.pr_read(7, isCrossRepository=True)
        problems["fork"] = check(w).problem
        assert "fork" in problems["fork"]
        w.pr_read(7, isCrossRepository=False)

        listed(w, (7, BRANCH), (9, BRANCH))
        problems["second_pr"] = check(w).problem
        assert "second open PR #9" in problems["second_pr"]
        listed(w, (7, BRANCH))

        w.set_gh(fail={"endpoint": "pr_view", "mode": "error"})
        problems["read_failed"] = check(w).problem
        assert "could not read" in problems["read_failed"]
        assert "ghp_" not in problems["read_failed"]
        w.set_gh(fail={})

        # Only reads: nothing forbidden reached gh, and every call is a read.
        state = w.gh_state()
        assert state.get("forbidden", []) == []
        verbs = {tuple(c[:2]) for c in state["calls"] if c[:1] == ["pr"]}
        assert verbs <= {("pr", "view"), ("pr", "list")}
        # The pinned view fields carry isCrossRepository.
        views = [c for c in state["calls"] if c[:2] == ["pr", "view"]]
        assert all("isCrossRepository" in c[-1] for c in views)
        w.record("problems", **problems)
        w.record("gh_verbs", verbs=sorted("pr " + v[1] for v in verbs))
        write_world_artifact(w, "pr_verify", "verify")
    finally:
        w.stop()


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "view", "7", "--repo", SLUG, "--json", "number,body"],
        ["pr", "view", "7", "--repo", SLUG, "--json", "isCrossRepository"],
        ["pr", "list", "--repo", SLUG, "--head", BRANCH, "--state", "all",
         "--limit", "100", "--json", "number"],
        ["pr", "list", "--repo", SLUG, "--head", BRANCH, "--state", "open",
         "--limit", "100", "--json", "number,body"],
        ["pr", "merge", "7", "--repo", SLUG],
    ],
)  # fmt: skip
def test_allowlist_refuses_other_shapes(argv):
    with pytest.raises(ValueError):
        gh_reads.check_argv(argv)


def test_allowlist_accepts_the_pinned_shapes():
    gh_reads.check_argv(
        ["pr", "view", "7", "--repo", SLUG, "--json", gh_reads.PR_VIEW_FIELDS]
    )
    gh_reads.check_argv(
        ["pr", "list", "--repo", SLUG, "--head", BRANCH, "--state", "open",
         "--limit", "100", "--json", "number"]
    )  # fmt: skip
    assert "isCrossRepository" in gh_reads.PR_VIEW_FIELDS
