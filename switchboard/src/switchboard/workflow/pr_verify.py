"""PR verification, a library for design B's `finish` (Pair Task 10).

`verify_pr` checks that a pull request is the one for this branch at this
HEAD. It takes plain values (no workflow view) and only reads: no write, no
event, no question. A problem is a plain sentence an agent can act on.

Ways it could pass a bad PR, written before the code:
1. a PR from a fork (`isCrossRepository`) is accepted;
2. a second open PR on the same head branch is not noticed;
3. a PR whose head is behind the local HEAD (not pushed) is accepted;
4. a PR URL of another repository is accepted;
5. a failed read counts as success;
6. (stacked PRs) a stack PR on another base than the one recorded.
"""

import re
from dataclasses import dataclass
from typing import Protocol

from switchboard.prwatch.gh_reads import PrState, ReadError


class GhReads(Protocol):
    async def pr_state(self, slug: str, number: int) -> PrState: ...

    async def open_prs_for_head(self, slug: str, branch: str) -> list[int]: ...


@dataclass(frozen=True)
class PrCheck:
    ok: bool
    problem: str | None
    number: int | None
    head_sha: str | None


_URL = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([0-9]+)/?$"
)


def _bad(problem: str) -> PrCheck:
    return PrCheck(False, problem, None, None)


async def verify_pr(
    reads: GhReads,
    *,
    repo_slug: str,
    branch: str,
    head_sha: str,
    pr_url: str,
    draft: bool | None = None,
    base: str | None = None,  # stacked PRs: the recorded base, when given
) -> PrCheck:
    m = _URL.match(pr_url)
    if not m or m.group(1).lower() != repo_slug.lower():
        return _bad(f"{pr_url} is not a PR of {repo_slug}")
    number = int(m.group(2))
    try:
        pr = await reads.pr_state(repo_slug, number)
        others = await reads.open_prs_for_head(repo_slug, branch)
    except ReadError as exc:
        if exc.kind == "not_found":
            return _bad(f"no PR at {pr_url}")
        return _bad(f"could not read the PR at {pr_url} ({exc.kind}); try again")
    if pr.head_ref != branch:
        return _bad(f"head is {pr.head_ref}, not {branch}")
    if base is not None and pr.base_ref != base:  # stacked PRs
        return _bad(f"base is {pr.base_ref}, not {base}")
    if pr.is_cross_repository is None:
        return _bad("could not tell whether the PR head is on a fork")
    if pr.is_cross_repository:
        return _bad("head is on a fork; open the PR from a branch of the repository")
    if pr.head_sha != head_sha:
        return _bad(f"PR head {pr.head_sha[:7]} is not HEAD {head_sha[:7]}; push first")
    if draft is not None and pr.is_draft != draft:
        return _bad("PR is a draft" if pr.is_draft else "PR is not a draft")
    for other in others:
        if other != number:
            return _bad(f"a second open PR #{other} has this head")
    return PrCheck(True, None, number, pr.head_sha)
