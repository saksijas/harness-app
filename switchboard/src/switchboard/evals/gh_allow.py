"""Read-only `gh` calls for `switchboard eval harvest` (P3 Task 2, ruling R1).

This is the evals allowlist: its own exact argv shapes, kept apart from the
PR watcher's list in `prwatch/gh_reads.py` so neither widens the other. It
reuses that module's typed errors (`ReadError`, `RateLimited`,
`classify_gh_failure`), its NDJSON parsing and its comment filters, and runs
gh the same way (`auth.env()`, a 30 s timeout, stderr never echoed). Nothing
here writes to GitHub: `check_argv` refuses (ValueError, before anything
runs) any argv that is not one of the shapes below.
"""

import os
import re
from dataclasses import dataclass
from typing import Any

from switchboard.core.github import GH_BASE_ENVS, GitHubAuth, Runner, run_cmd
from switchboard.prwatch import gh_reads
from switchboard.prwatch.gh_reads import ReadError, classify_gh_failure, parse_ndjson

MERGED_FIELDS = (
    "number,title,body,author,mergeCommit,baseRefName,files,mergedAt,headRefOid"
)
LIMIT_MAX = 1000

_S = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
_JQS = frozenset({gh_reads.ISSUE_JQ, gh_reads.REVIEW_COMMENT_JQ, gh_reads.REVIEW_JQ})
_ALLOWED = (
    re.compile(
        rf"^pr list --repo {_S} --state merged --json {MERGED_FIELDS} "
        r"--limit [1-9][0-9]{0,3}$"
    ),
    re.compile(
        rf"^api --paginate repos/{_S}/(issues/[0-9]+/comments"
        r"|pulls/[0-9]+/comments|pulls/[0-9]+/reviews) --jq JQ$"
    ),
)


@dataclass(frozen=True)
class MergedPr:
    number: int
    title: str
    body: str
    merge_sha: str
    base_ref: str
    files: tuple[str, ...]
    merged_at: str
    author: str  # "" when GitHub reports none (a deleted account)
    head_oid: str = ""  # the PR's last head commit ("" when not reported)


def check_argv(args: list[str]) -> None:
    """Refuse (ValueError) any argv that is not an allowlisted eval read."""
    shape = list(args)
    if "--jq" in shape:
        i = shape.index("--jq")
        if i + 1 >= len(shape) or shape[i + 1] not in _JQS:
            raise ValueError("gh eval read: filter not allowed")
        shape[i + 1] = "JQ"
    if any((not a) or any(c.isspace() for c in a) for a in shape):
        raise ValueError("gh eval read: argument not allowed")
    if not any(p.match(" ".join(shape)) for p in _ALLOWED):
        raise ValueError(f"gh eval read: not allowlisted: {' '.join(args[:2])}")
    # the regexes admit shapes; the values get the read layer's own rules
    if "--repo" in shape:
        gh_reads._slug(shape[shape.index("--repo") + 1])
    else:
        gh_reads._slug("/".join(shape[2].split("/")[1:3]))
    if "--limit" in shape and not 1 <= int(shape[shape.index("--limit") + 1]) <= (
        LIMIT_MAX
    ):
        raise ValueError(f"gh eval read: limit must be 1..{LIMIT_MAX}")


async def _gh(auth: GitHubAuth, args: list[str], runner: Runner):
    check_argv(args)
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), gh_reads.TIMEOUT_SECONDS)
    if res.timed_out:
        raise ReadError("timeout", f"gh {args[0]} timed out")
    if res.code != 0:
        raise classify_gh_failure(res.code, res.err)
    return res


def _merged(obj: Any) -> MergedPr:
    if not isinstance(obj, dict):
        raise ReadError("junk", "a pull request is not an object")
    number = obj.get("number")
    commit = obj.get("mergeCommit")
    oid = commit.get("oid") if isinstance(commit, dict) else None
    files = obj.get("files")
    if (
        isinstance(number, bool)
        or not isinstance(number, int)
        or number < 1
        or not isinstance(oid, str)
        or not gh_reads.SHA_RE.match(oid)
        or not isinstance(files, list)
        or not all(
            isinstance(f, dict) and isinstance(f.get("path"), str) for f in files
        )
    ):
        raise ReadError("junk", "pull request fields are not as expected")
    who = obj.get("author")
    if who is not None and not (
        isinstance(who, dict) and isinstance(who.get("login"), str)
    ):
        raise ReadError("junk", "author is not as expected")
    text = {}
    for key in ("title", "body", "baseRefName", "mergedAt"):
        v = obj.get(key)
        if v is None and key == "body":
            v = ""
        if not isinstance(v, str):
            raise ReadError("junk", f"field {key} is not text")
        text[key] = v
    head = obj.get("headRefOid")
    head_oid = head if isinstance(head, str) and gh_reads.SHA_RE.match(head) else ""
    return MergedPr(
        number,
        text["title"],
        text["body"],
        oid,
        text["baseRefName"],
        tuple(f["path"] for f in files),
        text["mergedAt"],
        who["login"] if who else "",
        head_oid,
    )


async def merged_prs(
    auth: GitHubAuth, slug: str, limit: int, *, runner: Runner = run_cmd
) -> list[MergedPr]:
    """The repo's merged PRs, newest first as gh lists them (at most `limit`;
    the caller's `--since` filter applies after the limit)."""
    if (
        isinstance(limit, bool)
        or not isinstance(limit, int)
        or not (1 <= limit <= LIMIT_MAX)
    ):
        raise ValueError(f"limit must be 1..{LIMIT_MAX}")
    args = ["pr", "list", "--repo", gh_reads._slug(slug), "--state", "merged"]
    args += ["--json", MERGED_FIELDS, "--limit", str(limit)]
    res = await _gh(auth, args, runner)
    data = gh_reads._json(res.out)
    if not isinstance(data, list):
        raise ReadError("junk", "pr list reply is not a list")
    return [_merged(o) for o in data]


async def pr_items(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> list[gh_reads.GhItem]:
    """Issue comments, review comments and reviews, all pages, or raise."""
    base = f"repos/{gh_reads._slug(slug)}"
    n = gh_reads._num(number)
    items: list[gh_reads.GhItem] = []
    for path, jq in (
        (f"{base}/issues/{n}/comments", gh_reads.ISSUE_JQ),
        (f"{base}/pulls/{n}/comments", gh_reads.REVIEW_COMMENT_JQ),
        (f"{base}/pulls/{n}/reviews", gh_reads.REVIEW_JQ),
    ):
        res = await _gh(auth, ["api", "--paginate", path, "--jq", jq], runner)
        items.extend(gh_reads._item(o) for o in parse_ndjson(res.out))
    return items
