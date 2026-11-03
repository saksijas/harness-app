"""055 Task 3: Core's GitHub writes for the review conversation (spec D3, D8).

Core-only, through `workflow/github_pr`'s pinned gh (`gh_text`,
`gh_json_strict`): stderr never reaches a message. Every value is checked
before gh runs (a slug, a number, an id).

- `post_review`: one COMMENT review with inline comments. A timeout or an
  unreadable reply may have posted it: the PR's reviews are read for the
  body's marker before anything is retried, so it is never posted twice
  blindly. A refusal with inline comments (GitHub's 422 for a line outside
  the diff) is retried once without them: the body already lists every
  finding, and the caller learns `inline=False`.
- `reply`, `issue_comment`: one comment in a thread or on the PR.
- `resolve_thread`: the thread whose first comment is `comment_id`
  (GraphQL `reviewThreads`, then `resolveReviewThread`).
"""

import json
import os
import re
import tempfile
from typing import Any

from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.prwatch import gh_reads
from switchboard.workflow.github_pr import GhFailed, GhUncertain, gh_json_strict

SLUG = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
BODY_MAX = 60_000
_THREADS = (
    "query($owner: String!, $name: String!, $number: Int!) { repository(owner:"
    " $owner, name: $name) { pullRequest(number: $number) { reviewThreads("
    "first: 100) { nodes { id isResolved comments(first: 1) { nodes {"
    " databaseId } } } } } } }"
)
_RESOLVE = (
    "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread"
    " { isResolved } } }"
)


def _check(slug: str, number: int) -> None:
    if not SLUG.fullmatch(slug):
        raise ValueError("bad repository slug")
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("bad pull request number")


def _id(got: Any) -> int:
    if not isinstance(got, dict) or isinstance(got.get("id"), bool):
        raise GhUncertain("gh api returned no id")
    if not isinstance(got.get("id"), int):
        raise GhUncertain("gh api returned no id")
    return int(got["id"])


async def _find_review(
    auth: GitHubAuth, slug: str, number: int, marker: str, runner: Runner
) -> int | None:
    items = await gh_reads.pr_items(auth, slug, number, runner=runner)
    for item in items:
        if item.kind == "review" and marker in item.body:
            return item.gh_id
    return None


async def post_review(
    auth: GitHubAuth,
    slug: str,
    number: int,
    *,
    sha: str,
    body: str,
    comments: list[dict[str, Any]],
    marker: str,
    runner: Runner = run_cmd,
    timeout: float = 30.0,
) -> tuple[int, bool]:
    """(review id, posted with its inline comments)."""
    _check(slug, number)
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("bad commit sha")
    inline = bool(comments)
    for attempt in (comments, []) if inline else ([],):
        payload = {
            "commit_id": sha, "event": "COMMENT", "body": body[:BODY_MAX],
            "comments": [
                {"path": c["path"], "line": int(c["line"]), "side": "RIGHT",
                 "body": c["body"][:BODY_MAX]}
                for c in attempt
            ],
        }  # fmt: skip
        fd, path = tempfile.mkstemp(prefix="sb-review-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(payload, fh)
            args = ["api", "-X", "POST", f"repos/{slug}/pulls/{number}/reviews",
                    "--input", path]  # fmt: skip
            try:
                got = await gh_json_strict(auth, args, timeout=timeout, runner=runner)
                return _id(got), bool(attempt)
            except GhUncertain:
                found = await _find_review(auth, slug, number, marker, runner)
                if found is None:
                    raise
                return found, bool(attempt)
            except GhFailed:
                if not attempt:
                    raise
        finally:
            os.unlink(path)
    raise GhFailed("gh api reviews failed")  # unreachable: the loop returns


async def reply(
    auth: GitHubAuth,
    slug: str,
    number: int,
    comment_id: int,
    body: str,
    *,
    runner: Runner = run_cmd,
) -> int:
    _check(slug, number)
    if isinstance(comment_id, bool) or not isinstance(comment_id, int):
        raise ValueError("bad comment id")
    args = ["api", "-X", "POST",
            f"repos/{slug}/pulls/{number}/comments/{comment_id}/replies",
            "-f", f"body={body[:BODY_MAX]}"]  # fmt: skip
    return _id(await gh_json_strict(auth, args, runner=runner))


async def issue_comment(
    auth: GitHubAuth, slug: str, number: int, body: str, *, runner: Runner = run_cmd
) -> int:
    _check(slug, number)
    args = ["api", "-X", "POST", f"repos/{slug}/issues/{number}/comments",
            "-f", f"body={body[:BODY_MAX]}"]  # fmt: skip
    return _id(await gh_json_strict(auth, args, runner=runner))


async def resolve_thread(
    auth: GitHubAuth,
    slug: str,
    number: int,
    comment_id: int,
    *,
    runner: Runner = run_cmd,
) -> bool:
    """True when the thread is resolved now (or was); False when no thread
    starts with `comment_id`."""
    _check(slug, number)
    owner, name = slug.split("/", 1)
    args = ["api", "graphql", "-f", f"query={_THREADS}", "-f", f"owner={owner}",
            "-f", f"name={name}", "-F", f"number={number}"]  # fmt: skip
    got = await gh_json_strict(auth, args, runner=runner)
    try:
        nodes = got["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
    except (KeyError, TypeError):
        raise GhUncertain("gh api graphql: no review threads") from None
    for node in nodes if isinstance(nodes, list) else []:
        first = ((node.get("comments") or {}).get("nodes") or [{}])[0]
        if first.get("databaseId") != comment_id:
            continue
        if node.get("isResolved") is True:
            return True
        ident = str(node.get("id") or "")
        if not re.fullmatch(r"[A-Za-z0-9_=-]{1,200}", ident):
            raise GhUncertain("gh api graphql: a bad thread id")
        args = ["api", "graphql", "-f", f"query={_RESOLVE}", "-f", f"id={ident}"]
        await gh_json_strict(auth, args, runner=runner)
        return True
    return False
