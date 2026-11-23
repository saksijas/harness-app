"""090: read the operator's open PRs on one repo, in one `gh api graphql`
search call (spec §3). It runs on the daemon's gh login, through `Runner`."""

import json
import os
from datetime import datetime  # 090 final fix
from typing import Any

from switchboard.config import Config
from switchboard.core.github import GH_BASE_ENVS, GitHubAuth, Runner, run_cmd
from switchboard.my_prs.models import Bucket, Kind, PrRow
from switchboard.prwatch.gh_reads import (
    FILES_CAP,
    TIMEOUT_SECONDS,
    ReadError,
    classify_gh_failure,
)

__all__ = ["Bucket", "Kind", "PrRow", "bucket_of", "kind_of", "open_prs"]

QUERY = """
query($q: String!) {
  search(query: $q, type: ISSUE, first: 100) {
    nodes {
      ... on PullRequest {
        number title url isDraft headRefName baseRefName headRefOid
        reviewDecision mergeable mergeStateStatus
        latestReviews(first: 50) {
          nodes { author { __typename login } state submittedAt }
        }
        reviewRequests(first: 30) {
          nodes { requestedReviewer { ... on User { login } } }
        }
        commits(last: 1) { nodes { commit { statusCheckRollup { state } } } }
        files(first: 100) { nodes { path } }
      }
    }
  }
}
""".strip()

BUCKET_ORDER: tuple[Bucket, ...] = (
    "changes_requested",
    "review_needed",
    "approved",
    "no_review",
    "draft",
)
_CI = {
    "SUCCESS": "green",
    "FAILURE": "failing",
    "ERROR": "failing",
    "PENDING": "running",
    "EXPECTED": "running",
}
_MERGE = {
    "CLEAN": "mergeable",
    "UNSTABLE": "mergeable",
    "HAS_HOOKS": "mergeable",
    "DIRTY": "conflicts",
    "BEHIND": "behind",
}


def review_of(decision: str | None, requested: list[str]) -> str:
    if decision == "CHANGES_REQUESTED":
        return "changes_requested"
    if decision == "APPROVED":
        return "approved"
    if decision == "REVIEW_REQUIRED" or requested:
        return "review_needed"
    return "none"


def bucket_of(draft: bool, decision: str | None, requested: list[str]) -> Bucket:
    if draft:
        return "draft"
    return {
        "changes_requested": "changes_requested",
        "approved": "approved",
        "review_needed": "review_needed",
        "none": "no_review",
    }[review_of(decision, requested)]  # type: ignore[return-value]


def kind_of(paths: list[str]) -> Kind:
    """Docs only, a spec or plan (docs, some under specs/ or plans/), or code.
    A list cut at gh's cap may hide code, so it is code."""
    if not paths or len(paths) >= FILES_CAP:
        return "code"
    if not all(p.startswith("docs/") for p in paths):
        return "code"
    for p in paths:
        parts = p.split("/")[1:-1]
        if "specs" in parts or "plans" in parts:
            return "spec"
    return "docs"


def _merge_of(node: dict[str, Any]) -> str:
    state = node.get("mergeStateStatus")
    if state in _MERGE:
        return _MERGE[state]
    return "conflicts" if node.get("mergeable") == "CONFLICTING" else "mergeable"


# 090 final fix
def _when(at: object) -> datetime | None:
    try:
        return datetime.fromisoformat(at) if isinstance(at, str) else None
    except ValueError:
        return None


# end 090 final fix


def _nodes(obj: Any, key: str) -> list[dict[str, Any]]:
    block = obj.get(key) if isinstance(obj, dict) else None
    nodes = block.get("nodes") if isinstance(block, dict) else None
    return [n for n in nodes or [] if isinstance(n, dict)]


def _row(node: dict[str, Any]) -> PrRow:
    requested = [
        r["requestedReviewer"]["login"]
        for r in _nodes(node, "reviewRequests")
        if isinstance(r.get("requestedReviewer"), dict)
        and r["requestedReviewer"].get("login")
    ]
    # 090 final fix: only people (a bot or an App cannot be asked to review:
    # one such login makes the whole requested_reviewers call 422)
    changes = [
        r
        for r in _nodes(node, "latestReviews")
        if r.get("state") == "CHANGES_REQUESTED"
        and isinstance(r.get("author"), dict)
        and r["author"].get("login")
    ]
    people = [r for r in changes if r["author"].get("__typename") == "User"]
    changes_by = sorted({r["author"]["login"] for r in people})
    dated = [
        (when, r["submittedAt"])
        for r in changes
        if (when := _when(r.get("submittedAt"))) is not None
    ]
    changes_at = max(dated)[1] if dated else None
    # end 090 final fix
    commits = _nodes(node, "commits")
    rollup = (
        (commits[0].get("commit") or {}).get("statusCheckRollup") if commits else None
    )
    paths = [f["path"] for f in _nodes(node, "files") if isinstance(f.get("path"), str)]
    decision, draft = node.get("reviewDecision"), bool(node["isDraft"])
    return PrRow(
        number=node["number"],
        title=node["title"],
        url=node["url"],
        draft=draft,
        head=node["headRefName"],
        base=node["baseRefName"],
        head_sha=node["headRefOid"],
        bucket=bucket_of(draft, decision, requested),
        kind=kind_of(paths),
        review=review_of(decision, requested),
        ci=_CI.get((rollup or {}).get("state"), "not_run"),
        merge=_merge_of(node),
        requested=requested,
        changes_by=changes_by,
        changes_at=changes_at,  # 090 final fix
    )


async def _graphql(auth: GitHubAuth, search: str, runner: Runner) -> Any:
    args = ["api", "graphql", "-f", f"query={QUERY}", "-f", f"q={search}"]
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), TIMEOUT_SECONDS)
    if res.timed_out:
        raise ReadError("timeout", "gh api graphql timed out")
    if res.code != 0:
        raise classify_gh_failure(res.code, res.err)
    try:
        return json.loads(res.out)
    except ValueError as exc:
        raise ReadError("junk", "reply is not JSON") from exc


async def open_prs(
    config: Config, auth: GitHubAuth, runner: Runner = run_cmd
) -> list[PrRow]:
    """The operator's open PRs on `my_prs.repo`, in bucket order (newest
    number first inside a bucket)."""
    alias = config.settings.my_prs.repo
    if alias is None:
        raise ReadError("failed", "my_prs.repo is not set")
    repo = config.repo(alias)
    if not repo.github:
        raise ReadError("failed", f"repo {alias} has no github slug")
    data = await _graphql(auth, f"is:pr is:open author:@me repo:{repo.github}", runner)
    try:
        nodes = [n for n in data["data"]["search"]["nodes"] if n and "number" in n]
        rows = [_row(n) for n in nodes]
    except (KeyError, TypeError) as exc:
        raise ReadError("junk", "search reply is not as expected") from exc
    heads = {r.head: r.number for r in rows}
    out = []
    for r in rows:
        if r.base != repo.default_branch and r.base in heads and r.merge != "conflicts":
            r = r.model_copy(update={"merge": f"stacked:#{heads[r.base]}"})
        out.append(r)
    out.sort(key=lambda r: (BUCKET_ORDER.index(r.bucket), -r.number))
    return out
