"""INFRA-403: the merge path through the ``gh`` CLI.

One adapter behind the existing :class:`~hermes_orchestrator.github.
GitHubTransport` port, serving exactly the two calls
:meth:`~hermes_orchestrator.github.GitHubClient.merge` makes -- its
pull-request read and its exact-head merge -- so the journal, the
classification and every caller stay unchanged:

- ``GET /repos/{owner}/{repo}/pulls/{n}`` ->
  ``gh pr view <n> -R owner/repo --json ...``
- ``PUT /repos/{owner}/{repo}/pulls/{n}/merge`` ->
  ``gh pr merge <n> -R owner/repo --squash --match-head-commit <sha>``

Authentication is ``gh``'s own; this module never reads, passes or logs a
token. No shell, arguments as a list, a bounded timeout per call.

The merge's OUTCOME is not parsed out of ``gh``'s prose. After the merge
command returns -- whatever its exit code -- the pull request is read
once and THAT decides it: merged at the expected head is a 200 carrying
the merge commit, a moved head is the 409 GitHub itself would have
answered, and anything else is a merge that did not happen.

Why it did not happen is ``gh``'s to say, and the client's to classify
(``GitHubClient._classify_refused_merge``), so the adapter hands it the
same shapes httpx would (fifth critique, I2):

- ``gh`` prints a failed API call as ``HTTP <status>: <message> (<url>)``
  (``HTTP <status> (<url>)`` when the answer had no message), usually
  inside a sentence of its own ("failed to merge pull request: HTTP
  502: ...") or as a trailing ``(HTTP 403)``, and sometimes after a
  warning line. Wherever that token appears in the output, the response
  is that status carrying the (sanitized) message: a 5xx, a 429 or a
  rate-limit 403 stays a wait however long it lasts; any other 4xx is a
  definitive refusal the client ends on the first merge (INFRA-478). 409
  is excepted -- on this port it means "the head moved", and the read
  just proved it did not.
- GitHub's own GraphQL answer (``GraphQL: <message> (mergePullRequest)``,
  the merge mutation ``gh`` sends) and ``gh``'s own refusal from its read
  of the pull request (``... is not mergeable: <why>``, sent before any
  mutation) are a 405 carrying that message: GitHub or ``gh`` answered and
  refused. GitHub's generic GraphQL server error ("Something went wrong
  while executing your query ... timeout") is its 5xx and is excepted.
- INFRA-478 (critique F-gh): ANY other failure text -- a connection
  reset, a TLS or dial timeout, ``EOF``, anything ``gh`` printed without
  an answer from GitHub -- is AMBIGUOUS: the mutation may have reached
  GitHub. It is a 502 carrying the text, which the client waits on and
  converges by re-reading, exactly as it does GitHub's own 5xx.
- ``gh`` exiting 0, or failing without printing anything, named no
  refusal: a 405 with NO message, which the client waits on for one
  lease and ends on the second merge.

Only those markers are read; nothing else in the text is interpreted
here.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from hermes_orchestrator.circleci import sanitize_text
from hermes_orchestrator.github import GitHubError, GitHubResponse

#: Longer than any merge GitHub completed on 2026-09-20, and -- together
#: with the TWO reads that can follow it (this adapter's own, and the
#: client's re-read of a refused merge) -- strictly shorter than the
#: attempt's own lease
#: (:data:`~hermes_orchestrator.github.MERGE_OUTCOME_WAIT_SECONDS` =
#: 360): 180 + 60 + 60 = 300.
#:
#: The merge timeout matches the httpx client's read timeout, but that
#: transport's arithmetic is NOT strict (INFRA-403 M1, third critique):
#: its reads use the same 180 s budget, so its worst case is 180 + 180 =
#: 360 -- exactly the lease. The lease can therefore expire while the
#: refusal classifier is still reading, and a second converger can
#: reclaim the row underneath it. That costs nothing and needs no
#: mechanism: the classifier's only write is a release compare-and-set
#: on its own claim token, which a reclaimed row ignores, and the new
#: owner converges the row from its own read.
GH_MERGE_TIMEOUT_SECONDS = 180.0
GH_READ_TIMEOUT_SECONDS = 60.0

_VIEW_FIELDS = (
    "number,state,isDraft,mergeable,mergedAt,mergeCommit,headRefOid,"
    "headRefName,baseRefName,isCrossRepository,headRepository,"
    "headRepositoryOwner"
)
_PULL_PATH = re.compile(r"^/repos/([^/]+/[^/]+)/pulls/([1-9][0-9]*)(/merge)?$")
_METHOD_FLAGS = {"squash": "--squash", "merge": "--merge", "rebase": "--rebase"}
_MERGEABLE = {"MERGEABLE": True, "CONFLICTING": False}
_GH_TOKEN = re.compile(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+")
#: The status in what ``gh`` prints for a failed API call (module
#: docstring). Searched, not anchored (sixth critique): real ``gh`` stderr
#: wraps the status in its own sentence ("failed to merge pull request:
#: HTTP 502: ..."), prints it as a trailing "(HTTP 403)", or puts a
#: warning line before it -- and an anchored match lost the status in all
#: three, falling back to "405 with a message", which the client ends on
#: the FIRST attempt. The literal ``HTTP `` plus a 4xx/5xx token not
#: followed by a digit is specific enough that a stray number in prose
#: (or ``HTTP 5020``, or a 3xx) is still no status.
_HTTP_STATUS = re.compile(r"HTTP ([45][0-9]{2})(?![0-9])")
#: INFRA-478 (critique F-gh): the two texts that are an ANSWER with no
#: status token -- GitHub's GraphQL error for the merge mutation, and
#: ``gh``'s own "is not mergeable: <why>" refusal, printed from its read
#: before any mutation. Anything else without a status is ambiguous.
_ANSWERED = re.compile(r"\bGraphQL: |\bis not mergeable: ")
#: GitHub's generic GraphQL server failure: its 5xx, not a refusal.
_GRAPHQL_SERVER_ERROR = re.compile(
    r"Something went wrong while executing your query", re.IGNORECASE
)

Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def _spawn(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    """The one place this module starts a process. Looked up at call time,
    so the test suite's guard (``tests/conftest.py``) can make any real
    ``gh`` invocation fail."""

    return subprocess.run(*args, **kwargs)


class GhCliMergeTransport:
    """The merge path's two GitHub calls, through ``gh``."""

    #: INFRA-403 (I3): read by ``GitHubClient.merge_transport_name`` so
    #: every wait message and ``merge_effect`` event names the path a
    #: merge actually took.
    merge_transport_name = "gh"

    def __init__(
        self,
        executable: str,
        *,
        runner: Runner | None = None,
        env: Mapping[str, str] | None = None,
        merge_timeout_seconds: float = GH_MERGE_TIMEOUT_SECONDS,
        read_timeout_seconds: float = GH_READ_TIMEOUT_SECONDS,
    ) -> None:
        if not executable:
            raise ValueError("the gh executable path is required")
        self._executable = executable
        self._runner = runner
        self._env = None if env is None else dict(env)
        self._merge_timeout = merge_timeout_seconds
        self._read_timeout = read_timeout_seconds

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> GitHubResponse:
        del query
        match = _PULL_PATH.match(path)
        if match is not None and method == "GET" and match.group(3) is None:
            return GitHubResponse(200, self._view(match.group(1), match.group(2)))
        if match is not None and method == "PUT" and match.group(3) is not None:
            return self._merge(match.group(1), match.group(2), dict(body or {}))
        raise GitHubError(
            f"the gh merge transport serves only the merge path, not {method} {path}"
        )

    def _merge(
        self, repository: str, number: str, body: dict[str, Any]
    ) -> GitHubResponse:
        sha = str(body.get("sha") or "")
        flag = _METHOD_FLAGS.get(str(body.get("merge_method")))
        if not sha or flag is None:
            raise GitHubError("a gh merge needs the expected head and a merge method")
        merged = self._run(
            ["pr", "merge", number, "-R", repository, flag, "--match-head-commit", sha],
            timeout=self._merge_timeout,
        )
        pull = self._view(repository, number)
        # INFRA-403 (I2): ``merged`` is checked FIRST, exactly as
        # ``GitHubClient.merge`` checks it -- a merge that LANDED must
        # never read as a race lost because the head ref moved after it
        # (a push to the branch, a head-ref rewrite, a stale read). The
        # caller proved the bound head open immediately before this call.
        if pull["merged"] and pull["merge_commit_sha"] is not None:
            return GitHubResponse(
                200, {"merged": True, "sha": pull["merge_commit_sha"]}
            )
        if pull["head"]["sha"] != sha:
            return GitHubResponse(409, {"message": "head branch was modified"})
        # Not merged, head unmoved: answer what ``gh`` said (module docstring).
        text = (merged.stderr or merged.stdout or "").strip()
        if merged.returncode == 0 or not text:
            return GitHubResponse(405, {})
        text = _clean(text)
        printed = _HTTP_STATUS.search(text)
        if printed is not None:
            status = int(printed.group(1))
        elif _GRAPHQL_SERVER_ERROR.search(text) or not _ANSWERED.search(text):
            status = 502  # no answer about this merge: ambiguous (docstring)
        else:
            status = 405
        return GitHubResponse(
            405 if status == 409 else status,
            {"message": f"gh pr merge exited {merged.returncode}: {text}"},
        )

    def _view(self, repository: str, number: str) -> dict[str, Any]:
        """The REST pull-request shape ``_parse_pull_request`` validates."""

        result = self._run(
            ["pr", "view", number, "-R", repository, "--json", _VIEW_FIELDS],
            timeout=self._read_timeout,
        )
        if result.returncode != 0:
            raise GitHubError(
                f"gh pr view exited {result.returncode}: {_clean(result.stderr)}"
            )
        try:
            view = json.loads(result.stdout)
        except ValueError as error:
            raise GitHubError("gh pr view did not print JSON") from error
        if not isinstance(view, dict):
            raise GitHubError("gh pr view did not print an object")
        state = view.get("state")
        merge_commit = view.get("mergeCommit")
        owner = view.get("headRepositoryOwner")
        head_repository = view.get("headRepository")
        head_full_name = (
            f"{owner.get('login')}/{head_repository.get('name')}"
            if view.get("isCrossRepository")
            and isinstance(owner, dict)
            and isinstance(head_repository, dict)
            else repository
        )
        return {
            "number": view.get("number"),
            "state": "open" if state == "OPEN" else "closed",
            "draft": view.get("isDraft"),
            "merged": state == "MERGED",
            "mergeable": _MERGEABLE.get(str(view.get("mergeable"))),
            "merge_commit_sha": (
                merge_commit.get("oid")
                if state == "MERGED" and isinstance(merge_commit, dict)
                else None
            ),
            "head": {
                "sha": view.get("headRefOid"),
                "ref": view.get("headRefName"),
                "repo": {"full_name": head_full_name},
            },
            "base": {
                "ref": view.get("baseRefName"),
                "repo": {"full_name": repository},
            },
        }

    def _run(
        self, arguments: Sequence[str], *, timeout: float
    ) -> subprocess.CompletedProcess[str]:
        try:
            return (self._runner or _spawn)(
                [self._executable, *arguments],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                stdin=subprocess.DEVNULL,
                env=self._env,
            )
        except subprocess.TimeoutExpired as error:
            raise GitHubError(
                f"gh {arguments[0]} {arguments[1]} timed out after {timeout:g}s"
            ) from error
        except OSError as error:
            raise GitHubError(f"gh could not be run: {type(error).__name__}") from error


def _clean(text: str | None) -> str:
    return sanitize_text(_GH_TOKEN.sub("[redacted]", text or ""), limit=300)
