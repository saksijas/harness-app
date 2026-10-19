"""GitHub issues calls on Phase 2a's read-only gh layer (P2b Task 2).

Core-only. Every call is a GET except one: `create_comment`, a POST to
`repos/{slug}/issues/{n}/comments` whose body travels in a temp file
(`--input`), never as `-f body=...`. Each argv is built here and checked
against this module's own allowlist (`check_issues_argv`, ValueError before
anything runs); 2a's `check_argv` list is not touched. Running, error
classification (`classify_gh_failure`), typed errors (`ReadError`,
`RateLimited`), NDJSON parsing and slug checks are 2a's. stderr is never
echoed into an error.

Lists read every page through `gh api --paginate` and count the rows: gh
fetches `per_page=50` pages, so a count over `pages * 50` means more pages
than we accept. Issues allow 4 pages (more is junk: the caller narrows the
window); label events allow 3 (more is `None`: provenance unknown).

Every URL in an answer must sit under `https://github.com/<slug>/issues/`
(comments and issues) or `https://api.github.com/repos/<slug>` (the
repository), otherwise the answer is junk.
"""

import json
import os
import re
import tempfile
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote

from switchboard.core.github import (
    GH_BASE_ENVS,
    GitHubAuth,
    GitHubError,
    Runner,
    run_cmd,
)
from switchboard.github_issues.models import (
    GhComment,
    GhIssue,
    GhLabelEvent,
    RepoMeta,
)
from switchboard.prwatch.gh_reads import (
    TIMEOUT_SECONDS,
    ReadError,
    _int,
    _json,
    _num,
    _slug,
    _str,
    classify_gh_failure,
    parse_ndjson,
)

PER_PAGE = 50
ISSUE_PAGES = 4
EVENT_PAGES = 3

_ISSUE_FIELDS = (
    "node_id: .node_id, number: .number, url: .html_url,"
    ' repository_url: .repository_url, title: .title, body: (.body // ""),'
    " state: .state, state_reason: .state_reason,"
    ' labels: [(.labels // [])[] | (if type == "object" then .name else . end)],'
    " assignees: [(.assignees // [])[].login],"
    ' updated_at: .updated_at, is_pr: has("pull_request")'
)
ISSUE_JQ = "{" + _ISSUE_FIELDS + "} | tojson"
ISSUES_JQ = ".[] | {" + _ISSUE_FIELDS + "} | tojson"
_COMMENT_FIELDS = (
    'id: .id, author: (.user.login // "ghost"), association: .author_association,'
    ' body: (.body // ""), created_at: .created_at, url: .html_url'
)
COMMENT_JQ = "{" + _COMMENT_FIELDS + "} | tojson"
COMMENTS_JQ = ".[] | {" + _COMMENT_FIELDS + "} | tojson"
EVENTS_JQ = (
    '.[] | {id: .id, event: .event, actor: (.actor.login // "ghost"),'
    " label: .label.name, created_at: .created_at} | tojson"
)
REPO_JQ = (
    "{default_branch: .default_branch, has_issues: .has_issues,"
    " can_push: (.permissions.push // false)} | tojson"
)
USER_JQ = "{login: .login} | tojson"
LABEL_JQ = "{name: .name} | tojson"  # P2b Task 8
_JQS = frozenset(
    {
        ISSUE_JQ,
        ISSUES_JQ,
        COMMENT_JQ,
        COMMENTS_JQ,
        EVENTS_JQ,
        REPO_JQ,
        USER_JQ,
        LABEL_JQ,  # P2b Task 8
    }
)

_S = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
_Q = r"[A-Za-z0-9%._~-]+"
_STATUS_RE = re.compile(r"HTTP ([1-5][0-9]{2})\b")
_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_SINCE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+(Z|[+-][0-9:]+)$")
_ALLOWED = (
    re.compile(
        rf"^api --paginate repos/{_S}/issues\?state=open(&labels={_Q})?"
        rf"(&assignee={_Q})?(&since={_Q})?&sort=updated&direction=asc"
        rf"&per_page={PER_PAGE} --jq JQ$"
    ),
    re.compile(rf"^api repos/{_S}/issues/[0-9]+ --jq JQ$"),
    re.compile(
        rf"^api --paginate repos/{_S}/issues/[0-9]+/comments\?per_page={PER_PAGE}"
        rf"(&since={_Q})? --jq JQ$"
    ),
    re.compile(
        rf"^api --paginate repos/{_S}/issues/[0-9]+/events\?per_page={PER_PAGE}"
        r" --jq JQ$"
    ),
    re.compile(rf"^api repos/{_S} --jq JQ$"),
    re.compile(r"^api user --jq JQ$"),
    # P2b Task 8: doctor and `github issues status` ask whether the label exists
    re.compile(rf"^api repos/{_S}/labels/{_Q} --jq JQ$"),
    re.compile(r"^api users/[A-Za-z0-9-]{1,39} --jq JQ$"),
    # the one write
    re.compile(
        rf"^api --method POST repos/{_S}/issues/[0-9]+/comments --input "
        r"[^\s]*/sb-issue-comment-[A-Za-z0-9_]+\.json --jq JQ$"
    ),
)


# P2b Task 6
class Listed(NamedTuple):
    """`list_updated`'s answer (unpacks like a tuple)."""

    issues: list[GhIssue]
    truncated: bool
    end: str | None = None
    tie: int = 0


# end P2b Task 6


class Uncertain(GitHubError):
    """A comment POST whose outcome is unknown (timeout or junk answer): it may
    or may not exist on GitHub. The caller reconciles; it never blindly retries."""


def check_issues_argv(args: list[str]) -> None:
    """Refuse (ValueError) any argv that is not an allowlisted issues call."""
    shape = list(args)
    if "--jq" not in shape:
        raise ValueError("gh issues: filter required")
    i = shape.index("--jq")
    if i + 1 >= len(shape) or shape[i + 1] not in _JQS:
        raise ValueError("gh issues: filter not allowed")
    shape[i + 1] = "JQ"
    if any((not a) or any(c.isspace() for c in a) for a in shape):
        raise ValueError("gh issues: argument not allowed")
    if not any(p.match(" ".join(shape)) for p in _ALLOWED):
        raise ValueError(f"gh issues: not allowlisted: {' '.join(args[:2])}")


async def _run(auth: GitHubAuth, args: list[str], runner: Runner):
    """Run an allowlisted issues call; the result on exit 0, else a typed error.
    (Same steps as gh_reads._gh, which is bound to the 2a allowlist.)"""
    check_issues_argv(args)
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), TIMEOUT_SECONDS)
    if res.timed_out:
        raise ReadError("timeout", f"gh {args[0]} timed out")
    if res.code == 0:
        return res
    err = classify_gh_failure(res.code, res.err)
    err.code = res.code  # type: ignore[union-attr]  # 127: gh never started
    m = _STATUS_RE.search(res.err)
    err.status = int(m.group(1)) if m else None  # type: ignore[union-attr]
    raise err


# --- parsing -------------------------------------------------------------------


def _bool(obj: dict[str, Any], key: str) -> bool:
    v = obj.get(key)
    if not isinstance(v, bool):
        raise ReadError("junk", f"field {key} is not true/false")
    return v


def _strs(obj: dict[str, Any], key: str) -> tuple[str, ...]:
    v = obj.get(key)
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ReadError("junk", f"field {key} is not a list of text")
    return tuple(v)


def _under(url: str, slug: str) -> bool:
    return url.lower().startswith(f"https://github.com/{slug.lower()}/issues/")


def _issue(obj: dict[str, Any], slug: str) -> tuple[GhIssue, bool]:
    url = _str(obj, "url")
    repo_url = _str(obj, "repository_url")
    state = _str(obj, "state")
    # Pair Task 22: a PR row (include_prs) may sit under /pull/ or /issues/
    is_pr = obj.get("is_pr") is True
    # end Pair Task 22
    if (
        not (_under(url, slug) or (is_pr and _under_pull(url, slug)))
        or repo_url.lower() != f"https://api.github.com/repos/{slug.lower()}"
        or state not in ("open", "closed")
    ):
        raise ReadError("junk", "issue fields are not as expected")
    issue = GhIssue(
        node_id=_str(obj, "node_id"),
        slug=slug,
        number=_int(obj, "number"),
        url=url,
        title=_str(obj, "title"),
        body=_str(obj, "body"),
        state=state,  # type: ignore[arg-type]
        state_reason=_str(obj, "state_reason", nullable=True),
        labels=_strs(obj, "labels"),
        assignees=_strs(obj, "assignees"),
        updated_at=_str(obj, "updated_at"),
        repository_url=repo_url,
        # Pair Task 22
        is_pr=is_pr,
        # end Pair Task 22
    )
    return issue, _bool(obj, "is_pr")


# Pair Task 22
def _under_pull(url: str, slug: str) -> bool:
    return url.lower().startswith(f"https://github.com/{slug.lower()}/pull/")


# end Pair Task 22


def _comment(obj: dict[str, Any], slug: str) -> GhComment:
    if not _under(_str(obj, "url"), slug):
        raise ReadError("junk", "comment url is outside the repository")
    return GhComment(
        id=_int(obj, "id"),
        author=_str(obj, "author"),
        association=_str(obj, "association"),
        body=_str(obj, "body"),
        created_at=_str(obj, "created_at"),
    )


def _event(obj: dict[str, Any]) -> GhLabelEvent | None:
    kind = _str(obj, "event")
    if kind not in ("labeled", "unlabeled"):
        return None
    return GhLabelEvent(
        id=_int(obj, "id"),
        label=_str(obj, "label"),
        actor=_str(obj, "actor"),
        event=kind,  # type: ignore[arg-type]
        created_at=_str(obj, "created_at"),
    )


def _one(text: str) -> dict[str, Any]:
    obj = _json(text)
    if not isinstance(obj, dict):
        raise ReadError("junk", "reply is not an object")
    return obj


def _since(since: str | None) -> str:
    if since is None:
        return ""
    if not _SINCE_RE.match(since):
        raise ValueError("bad since timestamp")
    return f"&since={quote(since, safe='')}"


# --- the API ---------------------------------------------------------------------


class IssuesApi:
    def __init__(self, auth: GitHubAuth, runner: Runner = run_cmd):
        self.auth = auth
        self.runner = runner

    async def _gh(self, args: list[str]):
        return await _run(self.auth, args, self.runner)

    async def list_updated(
        self,
        slug: str,
        *,
        label: str | None,
        assignee: str | None,
        since: str | None,
        # Pair Task 22
        include_prs: bool = False,
        # end Pair Task 22
    ) -> "Listed":
        """Open issues (not PRs) matching label/assignee, updated since,
        oldest update first (P2b Task 6, rulings R14 and round 2): past
        ISSUE_PAGES pages the window is cut after the first ISSUE_PAGES *
        PER_PAGE rows, keeping the whole run of rows that share the cut row's
        `updated_at` (every page is fetched already), so the caller can move
        on past that time without losing a row. `end` is the last kept raw
        row's `updated_at` (PRs included); `tie` the size of the run at the
        cut. Pair Task 22: `include_prs` keeps the rows the endpoint returns
        for PRs (`is_pr` set); the intake never asks for them."""
        slug = _slug(slug)
        q = "state=open"
        if label:
            q += f"&labels={quote(label, safe='')}"
        if assignee:
            q += f"&assignee={quote(assignee, safe='')}"
        q += f"{_since(since)}&sort=updated&direction=asc&per_page={PER_PAGE}"
        res = await self._gh(
            ["api", "--paginate", f"repos/{slug}/issues?{q}", "--jq", ISSUES_JQ]
        )
        rows = parse_ndjson(res.out)
        # P2b Task 6: a long window is cut, never refused, and never inside
        # a run of equal `updated_at`
        cap = ISSUE_PAGES * PER_PAGE
        truncated, tie = len(rows) > cap, 0
        # Pair Task 22: the Issues page wants the newest rows: the last `cap`
        # of the ascending list (the intake's watermark cut is unchanged)
        if truncated and include_prs:
            rows = rows[-cap:]
            truncated_for_page = True
        else:
            truncated_for_page = False
        # end Pair Task 22
        if truncated and not truncated_for_page:
            at = _str(rows[cap - 1], "updated_at")
            keep = cap
            while keep < len(rows) and _str(rows[keep], "updated_at") == at:
                keep += 1
            tie = sum(1 for r in rows[:keep] if _str(r, "updated_at") == at)
            rows = rows[:keep]
        end = _str(rows[-1], "updated_at") if rows else None
        # end P2b Task 6
        out = []
        for obj in rows:
            # Pair Task 22
            if _bool(obj, "is_pr") and not include_prs:
                continue  # a PR's html_url is /pull/N: dropped before any check
            # end Pair Task 22
            out.append(_issue(obj, slug)[0])
        return Listed(out, truncated, end, tie)

    async def issue(self, slug: str, number: int) -> GhIssue:
        slug, n = _slug(slug), _num(number)
        # P2b Task 6 (ruling R15): gone (404, 410) is `not_found`; an issue
        # GitHub now serves from another repository (a transfer redirects) is
        # `transferred`; anything else malformed stays `junk` (an outage).
        try:
            res = await self._gh(["api", f"repos/{slug}/issues/{n}", "--jq", ISSUE_JQ])
        except ReadError as exc:
            if getattr(exc, "status", None) == 410:
                raise ReadError("not_found", "gone") from None
            raise
        obj = _one(res.out)
        repo_url = obj.get("repository_url")
        if (
            isinstance(repo_url, str)
            and repo_url.lower().startswith("https://api.github.com/repos/")
            and repo_url.lower() != f"https://api.github.com/repos/{slug.lower()}"
        ):
            raise ReadError("transferred", "the issue is in another repository")
        # end P2b Task 6
        issue, is_pr = _issue(obj, slug)
        if issue.number != n:
            raise ReadError("junk", "issue number does not match")
        if is_pr:
            raise ReadError("not_found", "that number is a pull request")
        return issue

    async def comments(
        self, slug: str, number: int, *, since: str | None = None
    ) -> list[GhComment]:
        slug, n = _slug(slug), _num(number)
        path = f"repos/{slug}/issues/{n}/comments?per_page={PER_PAGE}{_since(since)}"
        res = await self._gh(["api", "--paginate", path, "--jq", COMMENTS_JQ])
        return [_comment(o, slug) for o in parse_ndjson(res.out)]

    async def label_events(self, slug: str, number: int) -> list[GhLabelEvent] | None:
        """Label events, oldest first; None when the history is longer than
        EVENT_PAGES pages (who labeled is then unknown)."""
        slug, n = _slug(slug), _num(number)
        path = f"repos/{slug}/issues/{n}/events?per_page={PER_PAGE}"
        res = await self._gh(["api", "--paginate", path, "--jq", EVENTS_JQ])
        rows = parse_ndjson(res.out)
        if len(rows) > EVENT_PAGES * PER_PAGE:
            return None
        events = [_event(o) for o in rows]
        return [e for e in events if e is not None]

    async def repo_meta(self, slug: str) -> RepoMeta:
        res = await self._gh(["api", f"repos/{_slug(slug)}", "--jq", REPO_JQ])
        obj = _one(res.out)
        return RepoMeta(
            default_branch=_str(obj, "default_branch"),
            has_issues=_bool(obj, "has_issues"),
            can_push=_bool(obj, "can_push"),
        )

    # P2b Task 8
    async def label_exists(self, slug: str, name: str) -> bool:
        """Whether the repository has a label called `name` (a 404 is no)."""
        path = f"repos/{_slug(slug)}/labels/{quote(name, safe='')}"
        try:
            res = await self._gh(["api", path, "--jq", LABEL_JQ])
        except ReadError as exc:
            if exc.kind == "not_found":
                return False
            raise
        return isinstance(_one(res.out).get("name"), str)

    # end P2b Task 8

    async def user_exists(self, login: str) -> bool:
        if not _LOGIN_RE.match(login):
            return False
        try:
            res = await self._gh(["api", f"users/{login}", "--jq", USER_JQ])
        except ReadError as exc:
            if exc.kind == "not_found":
                return False
            raise
        return isinstance(_one(res.out).get("login"), str)

    async def viewer_login(self) -> str:
        res = await self._gh(["api", "user", "--jq", USER_JQ])
        return _str(_one(res.out), "login")

    async def create_comment(self, slug: str, number: int, body: str) -> GhComment:
        """POST one comment. A timeout or a junk answer means the comment may
        exist: Uncertain, as is a plain failure with a 5xx or no status. A 4xx
        refusal, rate limit, auth, not-found and gh not starting (127) are
        certain failures."""
        slug, n = _slug(slug), _num(number)
        fd, name = tempfile.mkstemp(prefix="sb-issue-comment-", suffix=".json")
        try:
            with os.fdopen(fd, "w") as f:
                json.dump({"body": body}, f)
            args = [
                "api", "--method", "POST", f"repos/{slug}/issues/{n}/comments",
                "--input", name, "--jq", COMMENT_JQ,
            ]  # fmt: skip
            try:
                res = await self._gh(args)
                return _comment(_one(res.out), slug)
            except ReadError as exc:
                # a plain failure (5xx, dropped connection) may follow a created
                # comment; exit 127 (gh never started) and a 4xx status (a
                # definite refusal: 400, 422, a plain 403) are certainly unposted
                status = getattr(exc, "status", None)
                refused = status is not None and 400 <= status < 500
                spawned = getattr(exc, "code", None) != 127
                if exc.kind in ("timeout", "junk") or (
                    exc.kind == "failed" and spawned and not refused
                ):
                    raise Uncertain(exc.kind, "comment outcome unknown") from None
                raise
        finally:
            Path(name).unlink(missing_ok=True)
