"""GitHub through the daemon's own ``gh`` login.

Reviews post as the daemon's gh user, so every call goes through ``gh api``:
arguments as a list, no shell, a bounded timeout, and this module never
reads, passes or logs a token. The environment comes from
:func:`switchboard.core.github.github_auth` (pinned ``GH_CONFIG_DIR``, token
names dropped). :data:`GH_RUNNER` is the one process boundary (synchronous:
the engine runs in a worker thread); tests replace it.

The only write is :meth:`GhGitHub.submit_review`: a ``COMMENT`` review, or
-- with ``review_event: verdict`` -- ``APPROVE`` / ``REQUEST_CHANGES``
(:data:`REVIEW_EVENTS`). Write ordering belongs to the outbox, not here.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from switchboard.config import Config
from switchboard.core.github import GH_BASE_ENVS, GitHubAuth, github_auth
from switchboard.pr_review.markers import AGENT_MARKERS
from switchboard.workflow.plain_text import hygiene

if TYPE_CHECKING:
    from switchboard.pr_review.closure import ClosureInputs

GH_TIMEOUT_SECONDS: Final = 120.0
#: A release-order gate compares at most this many matching tags.
MAX_TAGS_CHECKED: Final = 15

_PR_URL = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/(\d+)(?:[/?#][^\s>|]*)?"
)


@dataclass(frozen=True)
class GhResult:
    code: int
    stdout: str
    stderr: str


def make_runner(
    auth: GitHubAuth,
) -> Callable[[Sequence[str], str | None], GhResult]:
    """A runner that executes ``auth.gh`` with the daemon's pinned gh login."""

    def run(argv: Sequence[str], stdin: str | None = None) -> GhResult:
        base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
        try:
            completed = subprocess.run(
                [auth.gh, *argv],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=GH_TIMEOUT_SECONDS,
                check=False,
                env=auth.env(base),
                cwd="/",
            )
        except subprocess.TimeoutExpired:
            return GhResult(124, "", f"gh timed out after {int(GH_TIMEOUT_SECONDS)}s")
        except FileNotFoundError:
            return GhResult(127, "", "gh is not installed")
        return GhResult(completed.returncode, completed.stdout, completed.stderr)

    return run


def _unconfigured(argv: Sequence[str], stdin: str | None = None) -> GhResult:
    return GhResult(127, "", "gh login is not configured (gh_config_dir unset)")


#: The ``gh`` process boundary. Tests replace it; :func:`configure_gh` points
#: it at the daemon's gh login. Never falls back to the ambient gh login.
GH_RUNNER: Callable[[Sequence[str], str | None], GhResult] = _unconfigured


def configure_gh(config: Config) -> bool:
    """Point :data:`GH_RUNNER` at the daemon's gh login. False (and the
    runner stays failing) when ``gh_config_dir`` is unset."""

    global GH_RUNNER
    auth = github_auth(config)
    if auth is None:
        GH_RUNNER = _unconfigured
        return False
    GH_RUNNER = make_runner(auth)
    return True


#: The review events :meth:`GhGitHub.submit_review` may post.
REVIEW_EVENTS: Final = frozenset({"COMMENT", "APPROVE", "REQUEST_CHANGES"})


class GitHubError(Exception):
    def __init__(
        self, message: str, *, status: int | None = None, transient: bool = False
    ) -> None:
        super().__init__(message)
        self.status = status
        #: GitHub was briefly unavailable (a 5xx or a timeout); a read may
        #: be tried again.
        self.transient = transient


@dataclass(frozen=True)
class PrRef:
    owner: str
    repo: str
    number: int

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    @property
    def short_name(self) -> str:
        return self.repo

    def __str__(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"


def find_pr_links(text: str) -> tuple[PrRef, ...]:
    """Every distinct PR link in ``text``, in order."""

    seen: dict[tuple[str, str, int], PrRef] = {}
    for match in _PR_URL.finditer(text):
        owner, repo, number = match.group(1), match.group(2), int(match.group(3))
        key = (owner.lower(), repo.lower(), number)
        seen.setdefault(key, PrRef(owner, repo, number))
    return tuple(seen.values())


def parse_pr_ref(value: str) -> PrRef:
    links = find_pr_links(value)
    if len(links) == 1:
        return links[0]
    match = re.fullmatch(r"([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)", value.strip())
    if match:
        return PrRef(match.group(1), match.group(2), int(match.group(3)))
    raise ValueError(f"not a pull request link or owner/repo#number: {value!r}")


@dataclass(frozen=True)
class PullRequest:
    ref: PrRef
    title: str
    body: str
    author: str
    head_sha: str
    base_sha: str
    head_ref: str
    base_ref: str
    state: str
    #: Comments and review bodies that carry a sign-off phrase
    #: (:func:`is_signoff`), read so the reviewer can judge a human sign-off
    #: the repository checklist asks for. Empty unless the review loaded them.
    signoffs: tuple[SignOff, ...] = ()
    #: Logins (and ``org/team`` slugs) asked to review on GitHub.
    requested_reviewers: tuple[str, ...] = ()
    #: Logins that already reviewed the PR as a person (this bot's reviews,
    #: which carry the head marker, are left out). With
    #: ``requested_reviewers``: who a gated item counts as asked.
    reviewers: tuple[str, ...] = ()

    @property
    def asked(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.requested_reviewers, *self.reviewers)))


@dataclass(frozen=True)
class SignOff:
    """A PR comment or review body that says it signs something off."""

    author: str
    url: str
    body: str


SIGNOFF_PATTERN: Final = re.compile(r"sign[\s-]?off", re.IGNORECASE)


def is_signoff(body: str) -> bool:
    return bool(SIGNOFF_PATTERN.search(body))


@dataclass(frozen=True)
class ChangedFile:
    path: str
    status: str
    #: Unified diff for the file; ``None`` for binary or oversized files.
    patch: str | None


@dataclass(frozen=True)
class ExistingReview:
    id: int
    author: str
    body: str
    url: str
    #: A review's state (``APPROVED``, ``CHANGES_REQUESTED``, ``COMMENTED``,
    #: ``DISMISSED``); empty for an issue comment.
    state: str = ""


_MARKER_NAMES = "|".join(re.escape(name) for name in AGENT_MARKERS)
_HEAD_MARKER = re.compile(
    rf"<!-- (?:{_MARKER_NAMES}) sha=([0-9a-f]{{40}}) release=([0-9a-f]+) -->"
)


def head_marker(body: str) -> tuple[str, str] | None:
    """``(sha, release)`` from the review's head marker, either spelling."""

    match = _HEAD_MARKER.search(body)
    return (match.group(1), match.group(2)) if match else None


_HTTP_STATUS = re.compile(r"HTTP (\d{3})")

#: Statuses GitHub returns while it is briefly unavailable. A read that
#: gets one is tried again; anything else (404, 401, a bad shape) is not.
TRANSIENT_STATUSES: Final = frozenset({500, 502, 503, 504})

#: Seconds to wait before each retry of a transient read failure. Three
#: tries in all, about 6s of waiting, well inside a review's budget.
READ_RETRY_DELAYS: Final = (2.0, 4.0)

#: Exit code the runner uses for a ``gh`` timeout.
_GH_TIMEOUT_EXIT: Final = 124


def _api_message(stdout: str) -> str:
    """The ``message`` of a GitHub API error body, if stdout is one."""

    try:
        body = json.loads(stdout)
    except ValueError:
        return ""
    message = body.get("message") if isinstance(body, dict) else None
    return " ".join(message.split())[:200] if isinstance(message, str) else ""


class GhGitHub:
    """The GitHub reads and the one write a review needs."""

    def __init__(
        self,
        runner: Callable[[Sequence[str], str | None], GhResult] | None = None,
        *,
        sleep: Callable[[float], None] = time.sleep,
        retry_delays: Sequence[float] = READ_RETRY_DELAYS,
    ):
        self._runner = runner
        self._sleep = sleep
        self._retry_delays = tuple(retry_delays)

    def _read(self, argv: Sequence[str]) -> Any:
        """A GET through ``gh``, tried again on a 5xx or a ``gh`` timeout.

        Reads only: re-sending a read is harmless, re-sending a review POST
        could post it twice, so writes stay on :meth:`_run`."""

        for delay in self._retry_delays:
            try:
                return self._run(argv)
            except GitHubError as error:
                if not error.transient:
                    raise
            self._sleep(delay)
        return self._run(argv)

    def _run(self, argv: Sequence[str], stdin: str | None = None) -> Any:
        runner = self._runner or GH_RUNNER
        result = runner(list(argv), stdin)
        if result.code != 0:
            # Raw stderr/stdout can carry token fragments and reaches the
            # outbox, store and logs: only the status code and the API
            # body's own ``message`` field are ever echoed.
            status = _HTTP_STATUS.search(result.stderr or "") or _HTTP_STATUS.search(
                result.stdout or ""
            )
            code = int(status.group(1)) if status else None
            detail = _api_message(result.stdout)
            what = f"HTTP {code}" if code else f"exit {result.code}"
            raise GitHubError(
                f"gh {' '.join(argv[:2])} failed ({what})"
                + (f": {detail}" if detail else ""),
                status=code,
                transient=code in TRANSIENT_STATUSES
                or (code is None and result.code == _GH_TIMEOUT_EXIT),
            )
        try:
            return json.loads(result.stdout) if result.stdout.strip() else None
        except ValueError:
            raise GitHubError(
                f"gh {' '.join(argv[:2])} returned non-JSON output"
            ) from None

    def viewer(self) -> str:
        data = self._read(["api", "user"])
        login = data.get("login") if isinstance(data, dict) else None
        if not isinstance(login, str) or not login:
            raise GitHubError("gh api user returned no login")
        return login

    def repository(self, owner: str, name: str) -> str:
        """The repository's full name, proving the login can read it."""

        data = self._read(["api", f"repos/{owner}/{name}"])
        if not isinstance(data, dict) or not data.get("full_name"):
            raise GitHubError(f"repos/{owner}/{name}: no repository in the response")
        return str(data["full_name"])

    def pull(self, ref: PrRef) -> PullRequest:
        data = self._read(["api", f"repos/{ref.full_name}/pulls/{ref.number}"])
        try:
            return PullRequest(
                ref=ref,
                title=str(data["title"]),
                body=str(data.get("body") or ""),
                author=str((data.get("user") or {}).get("login") or "ghost"),
                head_sha=str(data["head"]["sha"]),
                base_sha=str(data["base"]["sha"]),
                head_ref=str(data["head"]["ref"]),
                base_ref=str(data["base"]["ref"]),
                state="merged" if data.get("merged") else str(data.get("state")),
                requested_reviewers=tuple(
                    [
                        str(user.get("login"))
                        for user in data.get("requested_reviewers") or ()
                        if isinstance(user, dict) and user.get("login")
                    ]
                    + [
                        f"{ref.owner}/{team.get('slug')}"
                        for team in data.get("requested_teams") or ()
                        if isinstance(team, dict) and team.get("slug")
                    ]
                ),
            )
        except (KeyError, TypeError) as error:
            raise GitHubError(f"unexpected pull request shape ({error})") from None

    def _pages(self, path: str) -> list[dict[str, Any]]:
        pages = self._read(["api", "--paginate", "--slurp", path])
        if not isinstance(pages, list):
            raise GitHubError(f"{path}: expected a list of pages")
        items: list[dict[str, Any]] = []
        for page in pages:
            if isinstance(page, list):
                items.extend(item for item in page if isinstance(item, dict))
        return items

    def files(self, ref: PrRef) -> tuple[ChangedFile, ...]:
        return tuple(
            ChangedFile(
                path=str(item.get("filename")),
                status=str(item.get("status")),
                patch=item.get("patch") if isinstance(item.get("patch"), str) else None,
            )
            for item in self._pages(
                f"repos/{ref.full_name}/pulls/{ref.number}/files?per_page=100"
            )
        )

    def reviews(self, ref: PrRef) -> tuple[ExistingReview, ...]:
        return tuple(
            ExistingReview(
                id=int(item.get("id") or 0),
                author=str((item.get("user") or {}).get("login") or "ghost"),
                body=str(item.get("body") or ""),
                url=str(item.get("html_url") or ""),
                state=str(item.get("state") or ""),
            )
            for item in self._pages(
                f"repos/{ref.full_name}/pulls/{ref.number}/reviews?per_page=100"
            )
        )

    def issue_comments(self, ref: PrRef) -> tuple[ExistingReview, ...]:
        return tuple(
            ExistingReview(
                id=int(item.get("id") or 0),
                author=str((item.get("user") or {}).get("login") or "ghost"),
                body=str(item.get("body") or ""),
                url=str(item.get("html_url") or ""),
            )
            for item in self._pages(
                f"repos/{ref.full_name}/issues/{ref.number}/comments?per_page=100"
            )
        )

    def tags_containing(
        self, ref: PrRef, *, pattern: str = "v*", limit: int = MAX_TAGS_CHECKED
    ) -> tuple[str | None, tuple[str, ...]]:
        """``(merge commit, tags)`` for the PR ``ref``: its merge commit
        (``None`` while it is not merged) and the ``pattern`` tags, newest
        first, whose history contains it. A release-order gate ("a v* tag
        must contain the enum PR") clears when the tuple is not empty. Only
        the first ``limit`` matching tags are compared."""

        data = self._read(["api", f"repos/{ref.full_name}/pulls/{ref.number}"])
        if not isinstance(data, dict):
            raise GitHubError(f"{ref}: no pull request in the response")
        merged = data.get("merge_commit_sha") if data.get("merged") else None
        if not isinstance(merged, str) or not merged:
            return None, ()
        names = [
            str(item.get("name"))
            for item in self._read(["api", f"repos/{ref.full_name}/tags?per_page=100"])
            or ()
            if isinstance(item, dict)
            and isinstance(item.get("name"), str)
            and fnmatch.fnmatchcase(item["name"], pattern)
        ]
        found: list[str] = []
        for name in names[:limit]:
            compared = self._read(
                ["api", f"repos/{ref.full_name}/compare/{merged}...{name}"]
            )
            status = compared.get("status") if isinstance(compared, dict) else None
            # ``ahead``/``identical``: the tag is the merge commit or after it.
            if status in ("ahead", "identical"):
                found.append(name)
        return merged, tuple(found)

    def closure_inputs(self, ref: PrRef) -> ClosureInputs:
        from switchboard.pr_review.closure import CLOSURE_QUERY, parse_closure_inputs

        # A GraphQL query: sent as a POST but reads only, so it retries too.
        data = self._read(
            [
                "api",
                "graphql",
                "-f",
                f"query={CLOSURE_QUERY}",
                "-F",
                f"owner={ref.owner}",
                "-F",
                f"repo={ref.repo}",
                "-F",
                f"number={ref.number}",
            ]
        )
        if not isinstance(data, dict):
            raise GitHubError("closure query returned no object")
        if data.get("errors"):
            raise GitHubError(
                f"closure query failed: {json.dumps(data['errors'])[:300]}"
            )
        return parse_closure_inputs(data.get("data"))

    def submit_review(
        self,
        ref: PrRef,
        *,
        commit_id: str,
        body: str,
        comments: Sequence[dict[str, Any]],
        event: str = "COMMENT",
    ) -> tuple[int, str]:
        """Post a review (``event``, one of :data:`REVIEW_EVENTS`) pinned to
        ``commit_id`` (the reviewed sha, even if the head has moved since).
        Returns ``(review id, html url)``. Never retried: a second POST could
        post twice."""

        if event not in REVIEW_EVENTS:
            raise ValueError(f"not a review event: {event!r}")
        # The body and every inline comment are text for human readers, so
        # they pass plain-language hygiene before the send.
        payload = {
            "commit_id": commit_id,
            "event": event,
            "body": hygiene(body),
            "comments": [
                {**c, "body": hygiene(c["body"])}
                if isinstance(c.get("body"), str)
                else dict(c)
                for c in comments
            ],
        }
        path = f"repos/{ref.full_name}/pulls/{ref.number}/reviews"
        data = self._run(
            ["api", "--method", "POST", path, "--input", "-"], json.dumps(payload)
        )
        if not isinstance(data, dict) or not isinstance(data.get("id"), int):
            raise GitHubError("review submission returned no id")
        return int(data["id"]), str(data.get("html_url") or ref.url)

    def find_marked_review(
        self, ref: PrRef, sha: str, release: str
    ) -> ExistingReview | None:
        """The review already posted for ``(sha, release)``, under either the
        current or the legacy marker, or None. Only a review by the posting
        login counts (077 F15): a marker another user pasted is ignored. The
        login is read only when a marker matches."""

        viewer: str | None = None
        for existing in self.reviews(ref):
            if head_marker(existing.body) != (sha, release):
                continue
            if viewer is None:
                viewer = self.viewer()
            if existing.author == viewer:
                return existing
        return None

    def post_review(
        self,
        ref: PrRef,
        *,
        commit_id: str,
        release: str,
        body: str,
        body_without_inline: str,
        comments: Sequence[dict[str, Any]],
        event: str = "COMMENT",
        own_pr: bool = False,
    ) -> tuple[int, str, bool]:
        """Post once for ``(commit_id, release)``: ``(id, url, inline)``.

        An already-posted review for the pair is returned, not re-posted. On
        the poster's own PR the event is always ``COMMENT`` (GitHub refuses a
        verdict there). A 422 on an inline anchor moves every finding into the
        body and posts once more."""

        existing = self.find_marked_review(ref, commit_id, release)
        if existing is not None:
            return existing.id, existing.url, True
        if own_pr:
            event = "COMMENT"
        try:
            review_id, url = self.submit_review(
                ref, commit_id=commit_id, body=body, comments=comments, event=event
            )
            return review_id, url, True
        except GitHubError as error:
            if error.status != 422 or not comments:
                raise
        review_id, url = self.submit_review(
            ref, commit_id=commit_id, body=body_without_inline, comments=[], event=event
        )
        return review_id, url, False
