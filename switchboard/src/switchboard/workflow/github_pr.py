"""gh pull request wrappers for publication (M4 Task 6).

Core-only, like core/github.py: gh runs with the pinned GH_CONFIG_DIR and a
minimal environment. Two failure kinds matter to the caller (Task 15):

- `GhUncertain`: a timeout or a reply we cannot read. The effect may have
  happened (a PR may exist), so the caller reconciles with `list_prs` before
  any retry and never re-creates blindly.
- `GhFailed`: gh exited non-zero. Messages never carry gh's stderr, which can
  hold token fragments and reaches the dashboard.

`list_prs` returns what gh returned, parsed strictly; filtering out PRs from
other owners' branches of the same name is the caller's job (`gh pr list
--head` takes no `owner:branch`; pass `author=` the bot login to drop forks'
PRs server-side, and the limit is 100 so they cannot crowd ours out).

M4 security review: `create_pr` raises GhUncertain for every non-zero exit
(gh can fail after GitHub made the PR): the caller always reconciles with
`list_prs`. Every flag value is passed as `--flag=value`, so a title starting
with `-` is never read as a flag. A PR's url must be
https://github.com/<slug>/pull/<number> and its state OPEN, CLOSED or MERGED.
"""

import dataclasses  # Orchestrator control
import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.core.github import (
    GH_BASE_ENVS,
    CmdResult,
    GitHubAuth,
    GitHubError,
    Runner,
    rules_plan_unavailable,
    run_cmd,
)

URL_RE = "^https://github\\.com/{slug}/pull/([0-9]+)$"
LOGIN_RE = re.compile(r"^[A-Za-z0-9-]{1,39}(\[bot\])?$")
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
FIELDS = "number,url,state,isDraft,headRefOid,author,headRepositoryOwner"
TARGET_FIELDS = "headRefName,baseRefName,isCrossRepository"  # Orchestrator control
STATES = ("OPEN", "CLOSED", "MERGED")
LIST_LIMIT = 100


class GhUncertain(GitHubError):
    """Timeout or unreadable reply: the effect may have happened."""


class GhFailed(GitHubError):
    """gh exited non-zero."""


@dataclass(frozen=True)
class PrInfo:
    number: int
    url: str
    state: str
    is_draft: bool
    head_sha: str
    author: str
    # M4 Wave 3 review A (M3): the login owning the PR's head repository
    # (None when gh gives none, e.g. a deleted fork).
    head_owner: str | None = None
    # Orchestrator control: read only by `view_pr(..., target=True)` (a
    # delivery targeting the PR); None otherwise.
    head_ref: str | None = None
    base_ref: str | None = None
    cross_repo: bool | None = None
    # end Orchestrator control


def _what(args: Sequence[str]) -> str:
    return " ".join(args[:2])


async def _gh(
    auth: GitHubAuth, args: Sequence[str], timeout: float, runner: Runner
) -> str:
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), timeout)
    return _out(res, args, timeout)


def _out(res: CmdResult, args: Sequence[str], timeout: float) -> str:
    if res.timed_out:
        raise GhUncertain(f"gh {_what(args)} timed out after {timeout:g}s")
    if res.code != 0:
        # stderr deliberately left out: it can carry token fragments.
        raise GhFailed(f"gh {_what(args)} failed (exit {res.code})")
    return res.out


async def gh_text(
    auth: GitHubAuth,
    args: Sequence[str],
    *,
    timeout: float = 30.0,
    runner: Runner = run_cmd,
) -> str:
    return await _gh(auth, args, timeout, runner)


async def gh_json_strict(
    auth: GitHubAuth,
    args: Sequence[str],
    *,
    timeout: float = 30.0,
    runner: Runner = run_cmd,
) -> Any:
    out = await _gh(auth, args, timeout, runner)
    try:
        return json.loads(out)
    except ValueError as exc:
        raise GhUncertain(
            f"gh {_what(args)} returned something that is not JSON"
        ) from exc


# rulesets plan fix
@dataclass(frozen=True)
class RulesRead:
    """The rulesets that apply to a branch. `plan_unavailable`: GitHub said
    the repo's plan has none (a free-plan private repo), so `rules` is []."""

    rules: list[Any]
    plan_unavailable: bool = False


async def branch_rules(
    auth: GitHubAuth,
    slug: str,
    branch: str,
    *,
    timeout: float = 30.0,
    runner: Runner = run_cmd,
) -> RulesRead:
    """`gh api repos/<slug>/rules/branches/<branch>`. GitHub's plan 403 is no
    rulesets; any other failure raises GhFailed or GhUncertain (the caller
    fails closed), and a 200 that is not a JSON list raises GhUncertain.
    A `/` in the branch is sent as is: GitHub resolves it on this path."""
    args = ["api", f"repos/{slug}/rules/branches/{branch}"]
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), timeout)
    if not res.timed_out and rules_plan_unavailable(res.code, res.out, res.err):
        return RulesRead(rules=[], plan_unavailable=True)
    try:
        rules = json.loads(_out(res, args, timeout))
    except ValueError as exc:
        raise GhUncertain(
            f"gh {_what(args)} returned something that is not JSON"
        ) from exc
    if not isinstance(rules, list):
        raise GhUncertain(f"gh {_what(args)} returned something that is not a list")
    return RulesRead(rules=rules)


# end rulesets plan fix


def _pr(item: Any, slug: str) -> PrInfo:
    bad = GhUncertain("gh returned a pull request without the expected fields")
    if not isinstance(item, dict):
        raise bad
    author = item.get("author")
    number = item.get("number")
    values = (
        item.get("url"),
        item.get("state"),
        item.get("headRefOid"),
        author.get("login") if isinstance(author, dict) else None,
    )
    if (
        not isinstance(number, int)
        or isinstance(number, bool)
        or not all(isinstance(v, str) and v for v in values)
        or not isinstance(item.get("isDraft"), bool)
    ):
        raise bad
    url, state, head, login = values
    if not SHA_RE.fullmatch(head) or state not in STATES:
        raise bad
    want = f"https://github.com/{slug}/pull/{number}"
    if url.casefold() != want.casefold():
        raise GhUncertain(
            f"gh returned pull request {number} with a URL of another repo"
        )
    owner = item.get("headRepositoryOwner")
    head_owner = owner.get("login") if isinstance(owner, dict) else None
    if head_owner is not None and not (
        isinstance(head_owner, str) and LOGIN_RE.fullmatch(head_owner)
    ):
        raise bad
    return PrInfo(number, url, state, item["isDraft"], head, login, head_owner)


async def gh_login(auth: GitHubAuth, *, runner: Runner = run_cmd) -> str:
    data = await gh_json_strict(auth, ["api", "user"], runner=runner)
    login = data.get("login") if isinstance(data, dict) else None
    if not isinstance(login, str) or not LOGIN_RE.fullmatch(login):
        raise GhUncertain("gh api user did not return a GitHub login")
    return login


async def list_prs(
    auth: GitHubAuth,
    *,
    slug: str,
    head: str,
    base: str | None,  # Orchestrator control: None lists every base
    author: str | None = None,
    runner: Runner = run_cmd,
) -> list[PrInfo]:
    args = [
        "pr",
        "list",
        f"--repo={slug}",
        f"--head={head}",
        *([f"--base={base}"] if base is not None else []),
        "--state=all",
        f"--limit={LIST_LIMIT}",
        f"--json={FIELDS}",
    ]
    if author is not None:
        args.append(f"--author={author}")
    data = await gh_json_strict(auth, args, runner=runner)
    if not isinstance(data, list):
        raise GhUncertain("gh pr list did not return a list")
    return [_pr(item, slug) for item in data]


async def create_pr(
    auth: GitHubAuth,
    *,
    slug: str,
    base: str,
    head: str,
    title: str,
    body_file: Path,
    draft: bool,
    runner: Runner = run_cmd,
    timeout: float = 60.0,
) -> str:
    args = [
        "pr",
        "create",
        f"--repo={slug}",
        f"--base={base}",
        f"--head={head}",
        f"--title={title}",
        f"--body-file={body_file}",
    ]
    if draft:
        args.append("--draft")
    try:
        out = (await _gh(auth, args, timeout, runner)).strip().splitlines()
    except GhFailed as exc:
        raise GhUncertain(f"{exc}; the pull request may exist: reconcile") from exc
    url = out[-1].strip() if out else ""
    if not re.fullmatch(URL_RE.format(slug=re.escape(slug)), url, re.IGNORECASE):
        raise GhUncertain("gh pr create did not print this repo's pull request URL")
    return url


async def view_pr(
    auth: GitHubAuth,
    *,
    url: str,
    slug: str,
    runner: Runner = run_cmd,
    target: bool = False,  # Orchestrator control
) -> PrInfo:
    # Orchestrator control: `target` also reads the branches and whether the
    # head is in another repository (a fork), strictly.
    fields = f"{FIELDS},{TARGET_FIELDS}" if target else FIELDS
    args = ["pr", "view", url, f"--repo={slug}", f"--json={fields}"]
    item = await gh_json_strict(auth, args, runner=runner)
    pr = _pr(item, slug)
    if not target:
        return pr
    head, base, cross = (
        item.get("headRefName"),
        item.get("baseRefName"),
        item.get("isCrossRepository"),
    )
    if not (isinstance(head, str) and head and isinstance(base, str) and base):
        raise GhUncertain("gh returned a pull request without its branches")
    if not isinstance(cross, bool):
        raise GhUncertain("gh returned a pull request without isCrossRepository")
    return dataclasses.replace(pr, head_ref=head, base_ref=base, cross_repo=cross)
    # end Orchestrator control


# stacked PRs Task 4: Core's retarget of a stack's next PR once the PR below
# it merged. One fixed argv shape; a non-zero exit is GhFailed (the caller
# re-reads the PR before it says anything).
async def edit_pr_base(
    auth: GitHubAuth,
    *,
    slug: str,
    number: int,
    base: str,
    runner: Runner = run_cmd,
) -> None:
    from switchboard.workflow.gitops import BRANCH_RE

    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("bad pull request number")
    if not BRANCH_RE.fullmatch(base) or base.startswith("-") or ".." in base:
        raise ValueError("bad base branch")
    args = ["pr", "edit", str(number), f"--repo={slug}", f"--base={base}"]
    await _gh(auth, args, 30.0, runner)


# end stacked PRs Task 4


# 050 Task 8 (spec §6 Start over): Core closes a started-over task's open PR
# with a comment that links the new attempt. One fixed argv shape, built like
# edit_pr_base; a non-zero exit is GhFailed (the start over stands).
COMMENT_MAX = 1000


async def close_pr(
    auth: GitHubAuth,
    *,
    slug: str,
    number: int,
    comment: str,
    runner: Runner = run_cmd,
) -> None:
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("bad pull request number")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", slug):
        raise ValueError("bad repository slug")
    text = " ".join(comment.split())[:COMMENT_MAX]
    if not text:
        raise ValueError("the comment is empty")
    args = ["pr", "close", str(number), f"--repo={slug}", f"--comment={text}"]
    await _gh(auth, args, 30.0, runner)


# end 050 Task 8
