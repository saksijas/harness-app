"""Read-only `gh` calls for the PR watcher (P2 Task 1).

Core-only, like core/github.py. Every call is built here, checked against an
exact argv allowlist (`check_argv`, ValueError before anything runs) and run
through `run_cmd` with `auth.env()` and a 30 s timeout. Nothing here writes to
GitHub.

Errors are typed so the poller can tell them apart: `ReadError(kind)` for a
failed read and `RateLimited(retry_at)` for a rate limit, which is never a
failure and never counts toward parking. stderr is never echoed into an
error: it can carry token fragments, and error text reaches the dashboard.
Only the kind and a short redacted reason are kept.

Lists (`pr_items`) read every page of all three comment endpoints or raise;
a failure on page 2 is an error, never a silent first page. Each jq filter
emits one compact JSON object per line (NDJSON), so `gh api --paginate`
concatenates pages safely.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from switchboard.core.github import (
    GH_BASE_ENVS,
    GitHubAuth,
    GitHubError,
    Runner,
    run_cmd,
)

TIMEOUT_SECONDS = 30.0
RATE_LIMIT_DEFAULT = timedelta(minutes=15)
FILES_CAP = 100  # gh's `--json files` cap: a result of this length may be cut
COMPARE_CAP = 30  # commits read in detail; the rest are "new code, unread"

SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./-]{0,200}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
_URL_RE = re.compile(
    r"^https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([0-9]+)(?:[/?#].*)?$"
)
_SHORT_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([0-9]+)$")

PR_VIEW_FIELDS = (
    "number,url,state,headRefOid,baseRefName,headRefName,author,isDraft,mergedAt"
    ",isCrossRepository"  # Pair Task 10 (F20)
)
CHECK_FIELDS = "name,bucket,workflow"

ISSUE_JQ = (
    '.[] | {kind: "issue_comment", gh_id: .id, author: (.user.login // "ghost"),'
    ' association: .author_association, body: (.body // ""),'
    " created_at: .created_at} | tojson"
)
REVIEW_COMMENT_JQ = (
    '.[] | {kind: "review_comment", gh_id: .id, author: (.user.login // "ghost"),'
    ' association: .author_association, body: (.body // ""),'
    " created_at: .created_at, path: .path, line: (.line // .original_line),"
    " commit_id: .commit_id, in_reply_to: .in_reply_to_id} | tojson"
)
REVIEW_JQ = (
    '.[] | {kind: "review", gh_id: .id, author: (.user.login // "ghost"),'
    ' association: .author_association, body: (.body // ""),'
    " created_at: .submitted_at, commit_id: .commit_id,"
    " review_state: .state} | tojson"
)
COMPARE_JQ = "[.commits[].sha] | tojson"
COMMIT_JQ = (
    "{sha: .sha, message: .commit.message, parents: (.parents | length),"
    " files: [(.files // [])[] | {path: .filename, patch: .patch}]} | tojson"
)
# 071: the merge lane's reads (prwatch/merge_lane.py)
MERGE_VIEW_FIELDS = (
    "number,state,headRefOid,baseRefName,isDraft,mergeStateStatus,reviewDecision"
)
PARENTS_JQ = "[.parents[].sha] | tojson"
MERGE_SETTINGS_JQ = (
    "{squash: .allow_squash_merge, merge: .allow_merge_commit,"
    " rebase: .allow_rebase_merge} | tojson"
)
# end 071
# 081: the CI watcher's check read (prwatch/ci_watch.py): the link, state,
# description and times a check row needs
CI_CHECK_FIELDS = "name,state,bucket,link,description,startedAt,completedAt,workflow"
# end 081
_JQS = frozenset(
    {ISSUE_JQ, REVIEW_COMMENT_JQ, REVIEW_JQ, COMPARE_JQ, COMMIT_JQ, PARENTS_JQ,
     MERGE_SETTINGS_JQ}  # 071
)  # fmt: skip

_S = r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
_REF = r"[A-Za-z0-9_][A-Za-z0-9_./-]*"
_ALLOWED = (
    re.compile(rf"^pr view [0-9]+ --repo {_S} --json {PR_VIEW_FIELDS}$"),
    re.compile(rf"^pr view [0-9]+ --repo {_S} --json files$"),
    re.compile(rf"^pr view [0-9]+ --repo {_S} --json mergeCommit$"),  # P2 Task 9
    # Orchestrator repo tools: github_read's PR title (fenced as untrusted)
    re.compile(rf"^pr view [0-9]+ --repo {_S} --json title$"),
    # Pair Task 10: the open PRs of one head branch (a second PR is a problem)
    re.compile(
        rf"^pr list --repo {_S} --head {_REF} --state open --limit 100 --json number$"
    ),
    # end Pair Task 10
    re.compile(rf"^pr checks [0-9]+ --repo {_S} --json {CHECK_FIELDS}( --required)?$"),
    re.compile(
        rf"^api --paginate repos/{_S}/(issues|pulls)/[0-9]+/(comments|reviews) --jq JQ$"
    ),
    re.compile(rf"^api repos/{_S}/compare/{_REF}\.\.\.{_REF} --jq JQ$"),
    re.compile(rf"^api repos/{_S}/commits/[0-9a-f]{{40,64}} --jq JQ$"),
    # 071: the merge lane's PR read and the repo's merge methods
    re.compile(rf"^pr view [0-9]+ --repo {_S} --json {MERGE_VIEW_FIELDS}$"),
    re.compile(rf"^api repos/{_S} --jq JQ$"),
    # end 071
    # 081: the CI watcher's check details and a GitHub Action's failed log
    re.compile(rf"^pr checks [0-9]+ --repo {_S} --json {CI_CHECK_FIELDS}$"),
    re.compile(rf"^run view [0-9]+ --repo {_S} --log-failed$"),
    # end 081
)


class ReadError(GitHubError):
    """A read that failed; `kind` says how. args carry only kind and reason."""

    def __init__(
        self,
        # P2b Task 6: "transferred" (an issue now in another repository)
        kind: Literal["failed", "timeout", "junk", "auth", "not_found", "transferred"],
        reason: str = "",
    ):
        self.kind = kind
        self.reason = _redact(reason)[:200]
        super().__init__(kind, self.reason)

    def __str__(self) -> str:
        return f"{self.kind}: {self.reason}" if self.reason else self.kind


class RateLimited(GitHubError):
    """GitHub asked us to slow down; retry at `retry_at`. Not a failure."""

    def __init__(self, retry_at: datetime):
        self.retry_at = retry_at
        super().__init__(f"rate limited until {retry_at.isoformat()}")


_TOKEN_RE = re.compile(r"(gh[pousr]_|github_pat_)[A-Za-z0-9_]+")


def _redact(text: str) -> str:
    return _TOKEN_RE.sub("[redacted]", text)


@dataclass(frozen=True)
class PrState:
    number: int
    url: str
    state: Literal["OPEN", "CLOSED", "MERGED"]
    head_sha: str
    base_ref: str
    head_ref: str
    author: str
    is_draft: bool
    merged_at: str | None
    is_cross_repository: bool | None = None  # Pair Task 10: None = not reported


# 071
@dataclass(frozen=True)
class MergeView:
    """What the merge lane reads of a PR (`merge_view`)."""

    state: Literal["OPEN", "CLOSED", "MERGED"]
    head_sha: str
    base_ref: str
    is_draft: bool
    merge_state: str  # GitHub's mergeStateStatus (BEHIND, CLEAN, ...)
    review_decision: str | None


# end 071


@dataclass(frozen=True)
class GhItem:
    kind: Literal["issue_comment", "review", "review_comment"]
    gh_id: int
    author: str
    association: str
    body: str
    created_at: str
    path: str | None = None
    line: int | None = None
    commit_id: str | None = None
    in_reply_to: int | None = None
    review_state: str | None = None


@dataclass(frozen=True)
class Check:
    name: str
    bucket: Literal["pass", "fail", "pending", "skipping", "cancel"]
    workflow: str


@dataclass(frozen=True)
class ChecksRead:
    kind: Literal["none", "pending", "read"]
    required: tuple[Check, ...]
    all: tuple[Check, ...]


@dataclass(frozen=True)
class CommitInfo:
    sha: str
    message: str
    parents: int
    files: tuple[tuple[str, str | None], ...]  # (path, patch)


_BUCKETS = frozenset({"pass", "fail", "pending", "skipping", "cancel"})
_KINDS = frozenset({"issue_comment", "review", "review_comment"})
_STATES = frozenset({"OPEN", "CLOSED", "MERGED"})


# --- pure helpers ------------------------------------------------------------


def parse_pr_url(text: str) -> tuple[str, int]:
    """`https://github.com/o/r/pull/12[/files]` or `o/r#12` -> ("o/r", 12)."""
    s = text.strip()
    m = _URL_RE.match(s) or _SHORT_RE.match(s)
    if not m or int(m.group(2)) < 1:
        raise ValueError("not a GitHub pull request reference")
    # P2 final: one validator for every surface (the same rules as `_slug`)
    return _slug(m.group(1)), int(m.group(2))
    # end P2 final


def parse_ndjson(text: str) -> list[dict[str, Any]]:
    """One JSON object per line; pages from `--paginate` simply concatenate."""
    out: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError as exc:
            raise ReadError("junk", "a line is not JSON") from exc
        if not isinstance(obj, dict):
            raise ReadError("junk", "a line is not a JSON object")
        out.append(obj)
    return out


def classify_gh_failure(
    code: int, stderr: str, *, now: datetime | None = None
) -> ReadError | RateLimited:
    """Map a non-zero gh exit to a typed error (rows of the Task 1 table)."""
    now = now or datetime.now(UTC)
    low = stderr.lower()
    if code == 124:
        return ReadError("timeout", "gh timed out")
    if "api rate limit exceeded" in low or "secondary rate limit" in low:
        return RateLimited(_retry_at(low, now))
    if re.search(r"http (403|429)", low) and (
        "retry-after" in low or "x-ratelimit-reset" in low
    ):
        return RateLimited(_retry_at(low, now))
    if "http 401" in low or "bad credentials" in low:
        return ReadError("auth", "gh is not authenticated")
    if "http 404" in low or "could not resolve to a pullrequest" in low:
        return ReadError("not_found", "not found")
    return ReadError("failed", f"gh exited {code}")


def _retry_at(low: str, now: datetime) -> datetime:
    m = re.search(r"retry-after:\s*(\d+)", low)
    if m:
        return now + timedelta(seconds=max(1, int(m.group(1))))
    m = re.search(r"x-ratelimit-reset:\s*(\d+)", low)
    if m:
        at = datetime.fromtimestamp(int(m.group(1)), UTC)
        return at if at > now else now + timedelta(seconds=60)
    return now + RATE_LIMIT_DEFAULT


def classify_checks(
    read: ChecksRead,
) -> Literal["pending", "passed", "failed", "none"]:
    """Judge by `required` when there are required checks, else by `all`."""
    if read.kind == "none":
        return "none"
    judged = read.required or read.all
    if not judged:
        return "none"  # nothing to judge is never "passed"
    buckets = {c.bucket for c in judged}
    if buckets & {"fail", "cancel"}:
        return "failed"
    if "pending" in buckets or read.kind == "pending":
        return "pending"
    return "passed"


def check_argv(args: list[str]) -> None:
    """Refuse (ValueError) any argv that is not an allowlisted read."""
    shape = list(args)
    if "--jq" in shape:
        i = shape.index("--jq")
        if i + 1 >= len(shape) or shape[i + 1] not in _JQS:
            raise ValueError("gh read: filter not allowed")
        shape[i + 1] = "JQ"
    if any((not a) or any(c.isspace() for c in a) for a in shape):
        raise ValueError("gh read: argument not allowed")
    if not any(p.match(" ".join(shape)) for p in _ALLOWED):
        raise ValueError(f"gh read: not allowlisted: {' '.join(args[:2])}")


def _slug(slug: str) -> str:
    if not SLUG_RE.match(slug) or any(p.strip(".") == "" for p in slug.split("/")):
        raise ValueError("bad repository slug")
    return slug


def _num(number: int) -> int:
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError("bad pull request number")
    return number


def _ref(ref: str) -> str:
    if not REF_RE.match(ref) or ".." in ref or ref.endswith((".lock", "/", ".")):
        raise ValueError("bad ref")
    return ref


# --- running gh --------------------------------------------------------------


async def _gh(
    auth: GitHubAuth,
    args: list[str],
    runner: Runner,
    *,
    ok: tuple[int, ...] = (0,),
):
    """Run an allowlisted read. Returns the CmdResult when its code is in `ok`;
    otherwise raises ReadError / RateLimited. Callers may pass extra codes."""
    check_argv(args)
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), TIMEOUT_SECONDS)
    if res.timed_out:
        raise ReadError("timeout", f"gh {args[0]} timed out")
    if res.code in ok:
        return res
    raise classify_gh_failure(res.code, res.err)


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise ReadError("junk", "reply is not JSON") from exc


def _str(obj: dict[str, Any], key: str, *, nullable: bool = False) -> Any:
    v = obj.get(key)
    if v is None and nullable:
        return None
    if not isinstance(v, str):
        raise ReadError("junk", f"field {key} is not text")
    return v


def _int(obj: dict[str, Any], key: str, *, nullable: bool = False) -> Any:
    v = obj.get(key)
    if v is None and nullable:
        return None
    if isinstance(v, bool) or not isinstance(v, int):
        raise ReadError("junk", f"field {key} is not a number")
    return v


# --- reads -------------------------------------------------------------------


async def pr_state(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> PrState:
    args = ["pr", "view", str(_num(number)), "--repo", _slug(slug)]
    res = await _gh(auth, [*args, "--json", PR_VIEW_FIELDS], runner)
    obj = _json(res.out)
    if not isinstance(obj, dict):
        raise ReadError("junk", "reply is not an object")
    author = obj.get("author")
    state = _str(obj, "state")
    head = _str(obj, "headRefOid")
    draft = obj.get("isDraft")
    if (
        state not in _STATES
        or not SHA_RE.match(head)
        or not isinstance(draft, bool)
        or not isinstance(author, dict)
        or not isinstance(author.get("login"), str)
        or _int(obj, "number") != number
    ):
        raise ReadError("junk", "pull request fields are not as expected")
    cross = obj.get("isCrossRepository")  # Pair Task 10
    merged = obj.get("mergedAt")
    if merged is not None and not isinstance(merged, str):
        raise ReadError("junk", "mergedAt is not text")
    return PrState(
        number=number,
        url=_str(obj, "url"),
        state=state,
        head_sha=head,
        base_ref=_str(obj, "baseRefName"),
        head_ref=_str(obj, "headRefName"),
        author=author["login"],
        is_draft=draft,
        merged_at=merged or None,
        is_cross_repository=cross if isinstance(cross, bool) else None,  # Pair Task 10
    )


def _item(obj: dict[str, Any]) -> GhItem:
    kind = _str(obj, "kind")
    if kind not in _KINDS:
        raise ReadError("junk", "unknown item kind")
    return GhItem(
        kind=kind,  # type: ignore[arg-type]
        gh_id=_int(obj, "gh_id"),
        author=_str(obj, "author"),
        association=_str(obj, "association"),
        body=_str(obj, "body"),
        created_at=_str(obj, "created_at"),
        path=_str(obj, "path", nullable=True),
        line=_int(obj, "line", nullable=True),
        commit_id=_str(obj, "commit_id", nullable=True),
        in_reply_to=_int(obj, "in_reply_to", nullable=True),
        review_state=_str(obj, "review_state", nullable=True),
    )


async def pr_items(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> list[GhItem]:
    """Issue comments, reviews and review comments, all pages, or raise."""
    base = f"repos/{_slug(slug)}"
    n = _num(number)
    items: list[GhItem] = []
    for path, jq in (
        (f"{base}/issues/{n}/comments", ISSUE_JQ),
        (f"{base}/pulls/{n}/comments", REVIEW_COMMENT_JQ),
        (f"{base}/pulls/{n}/reviews", REVIEW_JQ),
    ):
        res = await _gh(auth, ["api", "--paginate", path, "--jq", jq], runner)
        items.extend(_item(o) for o in parse_ndjson(res.out))
    return items


def _checks(text: str) -> tuple[Check, ...]:
    data = _json(text)
    if not isinstance(data, list):
        raise ReadError("junk", "checks reply is not a list")
    out = []
    for c in data:
        if not isinstance(c, dict) or c.get("bucket") not in _BUCKETS:
            raise ReadError("junk", "a check is not as expected")
        out.append(Check(_str(c, "name"), c["bucket"], c.get("workflow") or ""))
    return tuple(out)


async def pr_checks(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> ChecksRead:
    """No CI and late CI are states, not errors: exit 1 with "no checks
    reported" is kind "none"; exit 8 (pending) parses as kind "pending". gh
    also exits 1 when a check failed, with the JSON on stdout: that parses."""
    args = ["pr", "checks", str(_num(number)), "--repo", _slug(slug)]
    args += ["--json", CHECK_FIELDS]

    async def one(extra: list[str]):
        check_argv([*args, *extra])
        base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
        res = await runner([auth.gh, *args, *extra], auth.env(base), TIMEOUT_SECONDS)
        if res.timed_out:
            raise ReadError("timeout", "gh pr checks timed out")
        return res

    res = await one([])
    if res.code == 1 and "no checks reported" in res.err.lower():
        return ChecksRead("none", (), ())
    if res.code not in (0, 8) and not (res.code == 1 and res.out.lstrip()[:1] == "["):
        raise classify_gh_failure(res.code, res.err)
    every = _checks(res.out)
    pending = res.code == 8 or any(c.bucket == "pending" for c in every)
    req = await one(["--required"])
    low = req.err.lower()
    if req.code == 1 and (
        "no required checks reported" in low or "no checks reported" in low
    ):
        required: tuple[Check, ...] = ()
    elif req.code not in (0, 8) and not (req.code == 1 and req.out.lstrip()[:1] == "["):
        raise classify_gh_failure(req.code, req.err)
    else:
        required = _checks(req.out)
    return ChecksRead("pending" if pending else "read", required, every)


async def pr_files(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> list[str]:
    """Changed file paths (gh caps at FILES_CAP: a list that long may be cut)."""
    res = await _gh(
        auth,
        ["pr", "view", str(_num(number)), "--repo", _slug(slug), "--json", "files"],
        runner,
    )
    obj = _json(res.out)
    files = obj.get("files") if isinstance(obj, dict) else None
    if not isinstance(files, list):
        raise ReadError("junk", "files reply is not a list")
    paths = []
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("path"), str):
            raise ReadError("junk", "a file entry has no path")
        paths.append(f["path"])
    return paths


# P2 Task 9
async def pr_merge_sha(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> str | None:
    """The merge commit of a merged PR (None while gh reports none)."""
    res = await _gh(
        auth,
        [
            "pr", "view", str(_num(number)), "--repo", _slug(slug),
            "--json", "mergeCommit",
        ],
        runner,
    )  # fmt: skip
    obj = _json(res.out)
    commit = obj.get("mergeCommit") if isinstance(obj, dict) else None
    if commit is None:
        return None
    oid = commit.get("oid") if isinstance(commit, dict) else None
    if not isinstance(oid, str) or not SHA_RE.match(oid):
        raise ReadError("junk", "mergeCommit is not a commit id")
    return oid


# end P2 Task 9


# Orchestrator repo tools
async def pr_title(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> str:
    """The PR's title (anyone's text: callers fence it)."""
    res = await _gh(
        auth,
        ["pr", "view", str(_num(number)), "--repo", _slug(slug), "--json", "title"],
        runner,
    )
    obj = _json(res.out)
    if not isinstance(obj, dict):
        raise ReadError("junk", "reply is not an object")
    return _str(obj, "title")


# end Orchestrator repo tools


# Pair Task 10
async def open_prs_for_head(
    auth: GitHubAuth, slug: str, branch: str, *, runner: Runner = run_cmd
) -> list[int]:
    """Numbers of the open PRs whose head branch is `branch` (read-only)."""
    if not REF_RE.match(branch):
        raise ValueError("bad branch name")
    res = await _gh(
        auth,
        ["pr", "list", "--repo", _slug(slug), "--head", branch, "--state", "open",
         "--limit", "100", "--json", "number"],
        runner,
    )  # fmt: skip
    rows = _json(res.out)
    if not isinstance(rows, list):
        raise ReadError("junk", "reply is not a list")
    return [_int(r, "number") for r in rows if isinstance(r, dict)]


class GhReads:
    """The reads `verify_pr` needs, bound to one login and one gh runner."""

    def __init__(self, auth: GitHubAuth, runner: Runner = run_cmd) -> None:
        self.auth, self.runner = auth, runner

    async def pr_state(self, slug: str, number: int) -> PrState:
        return await pr_state(self.auth, slug, number, runner=self.runner)

    async def open_prs_for_head(self, slug: str, branch: str) -> list[int]:
        return await open_prs_for_head(self.auth, slug, branch, runner=self.runner)


# end Pair Task 10


async def compare(
    auth: GitHubAuth, slug: str, base: str, head: str, *, runner: Runner = run_cmd
) -> list[CommitInfo]:
    """Commits in base...head, at most COMPARE_CAP read in detail (oldest
    first); a caller seeing COMPARE_CAP back treats the rest as unread."""
    root = f"repos/{_slug(slug)}"
    res = await _gh(
        auth,
        ["api", f"{root}/compare/{_ref(base)}...{_ref(head)}", "--jq", COMPARE_JQ],
        runner,
    )
    shas = _json(res.out)
    if not isinstance(shas, list) or not all(
        isinstance(s, str) and SHA_RE.match(s) for s in shas
    ):
        raise ReadError("junk", "compare reply is not a list of commits")
    out = []
    for sha in shas[:COMPARE_CAP]:
        r = await _gh(auth, ["api", f"{root}/commits/{sha}", "--jq", COMMIT_JQ], runner)
        o = _json(r.out)
        if not isinstance(o, dict) or not isinstance(o.get("files"), list):
            raise ReadError("junk", "commit reply is not as expected")
        files = []
        for f in o["files"]:
            patch = f.get("patch") if isinstance(f, dict) else None
            if not isinstance(f, dict) or not isinstance(f.get("path"), str):
                raise ReadError("junk", "a commit file has no path")
            if patch is not None and not isinstance(patch, str):
                raise ReadError("junk", "a patch is not text")
            files.append((f["path"], patch))
        out.append(
            CommitInfo(
                _str(o, "sha"), _str(o, "message"), _int(o, "parents"), tuple(files)
            )
        )
    return out


# 071: the merge lane's reads
_MERGE_STATES = frozenset(
    {"BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE"}
)


async def merge_view(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> MergeView:
    """The PR's state, head and GitHub's merge state (an unknown merge state
    reads as UNKNOWN: a wait, never a merge)."""
    args = ["pr", "view", str(_num(number)), "--repo", _slug(slug)]
    res = await _gh(auth, [*args, "--json", MERGE_VIEW_FIELDS], runner)
    obj = _json(res.out)
    if not isinstance(obj, dict):
        raise ReadError("junk", "reply is not an object")
    state, head, draft = _str(obj, "state"), _str(obj, "headRefOid"), obj.get("isDraft")
    if (
        state not in _STATES
        or not SHA_RE.match(head)
        or not isinstance(draft, bool)
        or _int(obj, "number") != number
    ):
        raise ReadError("junk", "pull request fields are not as expected")
    merge_state = obj.get("mergeStateStatus")
    decision = obj.get("reviewDecision")
    return MergeView(
        state=state,  # type: ignore[arg-type]
        head_sha=head,
        base_ref=_str(obj, "baseRefName"),
        is_draft=draft,
        merge_state=merge_state if merge_state in _MERGE_STATES else "UNKNOWN",
        review_decision=decision if isinstance(decision, str) and decision else None,
    )


async def commit_parents(
    auth: GitHubAuth, slug: str, sha: str, *, runner: Runner = run_cmd
) -> list[str]:
    """The commit's parents, first parent first."""
    if not SHA_RE.match(sha):
        raise ValueError("bad commit id")
    res = await _gh(
        auth, ["api", f"repos/{_slug(slug)}/commits/{sha}", "--jq", PARENTS_JQ], runner
    )
    parents = _json(res.out)
    if not isinstance(parents, list) or not all(
        isinstance(p, str) and SHA_RE.match(p) for p in parents
    ):
        raise ReadError("junk", "parents reply is not a list of commits")
    return parents


async def merge_methods(
    auth: GitHubAuth, slug: str, *, runner: Runner = run_cmd
) -> dict[str, bool]:
    """Which merge methods the repository allows (squash, merge, rebase)."""
    res = await _gh(
        auth, ["api", f"repos/{_slug(slug)}", "--jq", MERGE_SETTINGS_JQ], runner
    )
    obj = _json(res.out)
    if not isinstance(obj, dict):
        raise ReadError("junk", "repository reply is not an object")
    return {m: obj.get(m) is True for m in ("squash", "merge", "rebase")}


# end 071


# 081: the CI watcher's reads (prwatch/ci_watch.py)
@dataclass(frozen=True)
class CheckDetail:
    """One `gh pr checks` row with what the CI table needs."""

    name: str
    bucket: Literal["pass", "fail", "pending", "skipping", "cancel"]
    state: str | None
    link: str | None
    description: str | None
    started_at: str | None
    completed_at: str | None


def _opt_str(obj: dict[str, Any], key: str) -> str | None:
    v = obj.get(key)
    return v if isinstance(v, str) and v else None


def parse_check_details(text: str) -> tuple[CheckDetail, ...]:
    data = _json(text)
    if not isinstance(data, list):
        raise ReadError("junk", "checks reply is not a list")
    out = []
    for c in data:
        if not isinstance(c, dict) or c.get("bucket") not in _BUCKETS:
            raise ReadError("junk", "a check is not as expected")
        out.append(
            CheckDetail(
                name=_str(c, "name"), bucket=c["bucket"], state=_opt_str(c, "state"),
                link=_opt_str(c, "link"), description=_opt_str(c, "description"),
                started_at=_opt_str(c, "startedAt"),
                completed_at=_opt_str(c, "completedAt"),
            )
        )  # fmt: skip
    return tuple(out)


async def pr_check_details(
    auth: GitHubAuth, slug: str, number: int, *, runner: Runner = run_cmd
) -> tuple[CheckDetail, ...]:
    """Every check of the PR's head with its link (no checks: empty). gh
    exits 8 while one is pending and 1 when one failed, JSON on stdout."""
    args = ["pr", "checks", str(_num(number)), "--repo", _slug(slug)]
    res = await _gh(auth, [*args, "--json", CI_CHECK_FIELDS], runner, ok=(0, 1, 8))
    if res.code == 1 and res.out.lstrip()[:1] != "[":
        if "no checks reported" in res.err.lower():
            return ()
        raise classify_gh_failure(res.code, res.err)
    return parse_check_details(res.out)


class LogTooBig(Exception):
    """A failed log over the caller's `max_bytes` (or over what run_cmd keeps):
    not returned, never read whole."""


async def run_failed_log(
    auth: GitHubAuth,
    slug: str,
    run_id: int,
    *,
    max_bytes: int,
    runner: Runner = run_cmd,
) -> str:
    """`gh run view <run> --log-failed`: the failed steps' log of a GitHub
    Actions run (raw text; the caller redacts and caps it). run_cmd reads at
    most its own cap of stdout; a log over that or over `max_bytes` raises
    LogTooBig."""
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
        raise ValueError("bad run id")
    args = ["run", "view", str(run_id), "--repo", _slug(slug), "--log-failed"]
    res = await _gh(auth, args, runner)
    if getattr(res, "out_truncated", False) or len(res.out) > max_bytes:
        raise LogTooBig()
    if len(res.out.encode("utf-8", "replace")) > max_bytes:
        raise LogTooBig()
    return res.out


# end 081
