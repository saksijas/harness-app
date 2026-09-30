"""INFRA-403: the ``gh`` merge transport, through an injected runner.

``gh`` is the OPT-IN merge path (``HARNESS_MERGE_TRANSPORT=gh``); httpx
stays the default. These tests drive the adapter the way
``GitHubClient.merge`` drives it -- the two merge-path calls and nothing
else -- with a fake runner that records the exact argv, so no process is
ever started (``tests/conftest.py``'s autouse guard still refuses the
real binary: nothing here injects a runner past it).

Whether the merge HAPPENED is never decided from ``gh``'s prose: after
the merge command returns, whatever its exit code, the pull request is
read once and THAT read decides it. Only for a merge the read proves did
not happen does ``gh``'s own output speak, and only its
``HTTP <status>`` token, wherever in the output it appears (fifth
critique I2, sixth critique) -- so the client classifies a
``gh`` failure exactly as it classifies httpx's.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from typing import Any

import pytest

from hermes_orchestrator import merge_flow
from hermes_orchestrator.db import Database
from hermes_orchestrator.gh_merge_transport import (
    _VIEW_FIELDS,
    GH_MERGE_TIMEOUT_SECONDS,
    GH_READ_TIMEOUT_SECONDS,
    GhCliMergeTransport,
)
from hermes_orchestrator.github import (
    GITHUB_HTTP_TIMEOUT,
    MERGE_OUTCOME_WAIT_SECONDS,
    GitHubClient,
    GitHubError,
    MergeBlocked,
    MergeEffectJournal,
    MergeOutcomePending,
)

GH = "/opt/homebrew/bin/gh"
REPOSITORY = "j-paterson/demo"
NUMBER = 4031
HEAD = "a403".ljust(40, "1")
MOVED = "b403".ljust(40, "2")
MERGE_SHA = "c403".ljust(40, "3")
PULL_PATH = f"/repos/{REPOSITORY}/pulls/{NUMBER}"
BODY = {"sha": HEAD, "merge_method": "squash"}
#: A token-shaped string: it must never reach a message.
TOKEN = "ghp_" + "A1b2C3d4" * 5


def view(
    *,
    state: str = "OPEN",
    head: str = HEAD,
    mergeable: str = "MERGEABLE",
    merge_commit: str | None = None,
) -> str:
    import json

    return json.dumps(
        {
            "number": NUMBER,
            "state": state,
            "isDraft": False,
            "mergeable": mergeable,
            "mergedAt": None if state != "MERGED" else "2026-09-20T12:00:00Z",
            "mergeCommit": None if merge_commit is None else {"oid": merge_commit},
            "headRefOid": head,
            "headRefName": "feature/eng-403",
            "baseRefName": "main",
            "isCrossRepository": False,
            "headRepository": {"name": "demo"},
            "headRepositoryOwner": {"login": "j-paterson"},
        }
    )


@dataclass
class Runner:
    """A fake ``subprocess.run``: serves queued results in order and
    records every call's argv, timeout and environment."""

    results: list[Any] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __call__(self, arguments: Any, **kwargs: Any) -> Any:
        self.calls.append({"argv": list(arguments), **kwargs})
        result = self.results.pop(0)
        if isinstance(result, BaseException):
            raise result
        return result

    @property
    def argv(self) -> list[list[str]]:
        return [call["argv"] for call in self.calls]


def completed(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[GH], returncode=returncode, stdout=stdout, stderr=stderr
    )


def transport(runner: Runner, **overrides: Any) -> GhCliMergeTransport:
    return GhCliMergeTransport(GH, runner=runner, **overrides)


def merge(runner: Runner, body: dict[str, Any] | None = None) -> Any:
    return transport(runner).request(
        "PUT", f"{PULL_PATH}/merge", body=BODY if body is None else body
    )


# -- the exact command ------------------------------------------------------


def test_the_merge_argv_is_head_guarded_and_carries_no_dangerous_flag() -> None:
    runner = Runner([completed(), completed(stdout=view())])

    merge(runner)

    assert runner.argv[0] == [
        GH,
        "pr",
        "merge",
        str(NUMBER),
        "-R",
        REPOSITORY,
        "--squash",
        "--match-head-commit",
        HEAD,
    ]
    assert runner.argv[1] == [
        GH,
        "pr",
        "view",
        str(NUMBER),
        "-R",
        REPOSITORY,
        "--json",
        _VIEW_FIELDS,
    ]
    flat = " ".join(argument for argv in runner.argv for argument in argv)
    for forbidden in ("--auto", "--admin", "--delete-branch", "--body", "|", ";"):
        assert forbidden not in flat
    # No shell, no prompt, bounded timeouts, and nothing token-shaped.
    assert [call["timeout"] for call in runner.calls] == [
        GH_MERGE_TIMEOUT_SECONDS,
        GH_READ_TIMEOUT_SECONDS,
    ]
    assert all(call["stdin"] is subprocess.DEVNULL for call in runner.calls)
    assert all(call["check"] is False for call in runner.calls)
    assert all(call["capture_output"] and call["text"] for call in runner.calls)
    assert "ghp_" not in flat and "github_pat_" not in flat


@pytest.mark.parametrize(
    ("method", "flag"),
    [("squash", "--squash"), ("merge", "--merge"), ("rebase", "--rebase")],
)
def test_the_merge_method_is_preserved(method: str, flag: str) -> None:
    runner = Runner([completed(), completed(stdout=view())])

    merge(runner, {"sha": HEAD, "merge_method": method})

    assert runner.argv[0][6] == flag


def test_the_adapter_passes_the_environment_it_was_given_and_adds_nothing() -> None:
    runner = Runner([completed(), completed(stdout=view())])
    base = {"PATH": "/opt/homebrew/bin"}

    GhCliMergeTransport(GH, runner=runner, env=base).request(
        "PUT", f"{PULL_PATH}/merge", body=BODY
    )

    assert [call["env"] for call in runner.calls] == [base, base]


def test_a_merge_without_the_expected_head_or_a_method_is_refused() -> None:
    runner = Runner([])

    for body in ({"merge_method": "squash"}, {"sha": HEAD, "merge_method": "octopus"}):
        with pytest.raises(GitHubError, match="expected head and a merge method"):
            merge(runner, body)
    assert runner.calls == []


def test_only_the_two_merge_path_calls_are_served() -> None:
    runner = Runner([])

    for method, path in (
        ("GET", f"{PULL_PATH}/merge"),
        ("PUT", PULL_PATH),
        ("POST", f"/repos/{REPOSITORY}/pulls"),
        ("GET", "/repos/j-paterson/demo/issues/1"),
    ):
        with pytest.raises(GitHubError, match="serves only the merge path"):
            transport(runner).request(method, path)
    assert runner.calls == []


# -- what the post-merge read decides ---------------------------------------


def test_a_merge_that_landed_is_a_200_with_the_merge_commit() -> None:
    runner = Runner(
        [completed(), completed(stdout=view(state="MERGED", merge_commit=MERGE_SHA))]
    )

    response = merge(runner)

    assert response.status == 200
    assert response.payload == {"merged": True, "sha": MERGE_SHA}


def test_a_merge_that_landed_reads_as_merged_even_if_the_head_ref_moved() -> None:
    """INFRA-403 (I2): ``merged`` is checked before the head, exactly as
    ``GitHubClient.merge`` checks it -- a push to the branch after the
    merge must not turn a landed merge into a race lost."""

    runner = Runner(
        [
            completed(),
            completed(stdout=view(state="MERGED", head=MOVED, merge_commit=MERGE_SHA)),
        ]
    )

    response = merge(runner)

    assert response.status == 200
    assert response.payload == {"merged": True, "sha": MERGE_SHA}


def test_a_moved_head_with_no_merge_is_the_409_github_itself_answers() -> None:
    runner = Runner([completed(returncode=1), completed(stdout=view(head=MOVED))])

    response = merge(runner)

    assert response.status == 409
    assert response.payload == {"message": "head branch was modified"}


def test_a_refused_merge_is_a_405_carrying_ghs_own_message() -> None:
    runner = Runner(
        [
            completed(
                returncode=1,
                stderr="Pull request is not mergeable: the merge commit "
                "cannot be cleanly created.",
            ),
            completed(stdout=view(mergeable="CONFLICTING")),
        ]
    )

    response = merge(runner)

    assert response.status == 405
    assert "exited 1" in response.payload["message"]
    assert "not mergeable" in response.payload["message"]


def test_a_merge_still_in_progress_is_a_405_the_client_waits_on() -> None:
    runner = Runner(
        [
            completed(
                returncode=1,
                stderr="GraphQL: Merge already in progress (mergePullRequest)",
            ),
            completed(stdout=view()),
        ]
    )

    response = merge(runner)

    assert response.status == 405
    assert "Merge already in progress" in response.payload["message"]


def test_a_token_in_ghs_output_never_reaches_the_message() -> None:
    runner = Runner(
        [
            completed(returncode=1, stderr=f"HTTP 401: Bad credentials ({TOKEN})"),
            completed(stdout=view()),
        ]
    )

    response = merge(runner)

    assert TOKEN not in response.payload["message"]
    assert "[redacted]" in response.payload["message"]


# -- gh's own ``HTTP <status>`` is the status (fifth critique, I2) ------------


#: What ``gh`` prints for a failed API call: ``HTTP <status>: <message>
#: (<url>)``, or ``HTTP <status> (<url>)`` when the answer had no message.
GRAPHQL = "https://api.github.com/graphql"
BAD_GATEWAY = f"HTTP 502: Bad Gateway ({GRAPHQL})"
GATEWAY_TIMEOUT = f"HTTP 504 ({GRAPHQL})"
TOO_MANY = f"HTTP 429: Too Many Requests ({GRAPHQL})"
RATE_LIMITED = f"HTTP 403: API rate limit exceeded for user ID 1. ({GRAPHQL})"
NOT_ACCESSIBLE = f"HTTP 403: Resource not accessible by integration ({GRAPHQL})"
UNPROCESSABLE = f"HTTP 422: Required status check ci is expected ({GRAPHQL})"
POLICY = (
    "X Pull request #4031 is not mergeable: "
    "the base branch policy prohibits the merge."
)
#: GitHub's GraphQL answers, as ``gh`` prints them (no HTTP token).
NOT_MERGEABLE_GRAPHQL = "GraphQL: Pull request is not mergeable (mergePullRequest)"
NO_PERMISSION_GRAPHQL = (
    "GraphQL: octo does not have the correct permissions to execute "
    "`MergePullRequest` (mergePullRequest)"
)
SUBMITTED_TOO_QUICKLY = "GraphQL: was submitted too quickly (mergePullRequest)"
GRAPHQL_SERVER_ERROR = (
    "GraphQL: Something went wrong while executing your query. This may be "
    "the result of a timeout, or it could be a GitHub bug."
)
#: Transport failures ``gh`` prints: no answer from GitHub at all.
CONNECTION_RESET = (
    f'Post "{GRAPHQL}": read tcp 10.0.0.2:50000->140.82.112.6:443: '
    "read: connection reset by peer"
)
TLS_TIMEOUT = f'Post "{GRAPHQL}": net/http: TLS handshake timeout'
#: The shapes real ``gh`` stderr takes around that status: its own
#: wrapping sentence, the trailing ``(HTTP <status>)`` form, and a
#: warning line printed before it. The status is read wherever it is.
WRAPPED = f"failed to merge pull request: {BAD_GATEWAY}"
SUFFIXED = "gh: Resource not accessible by integration (HTTP 403)"
AFTER_A_WARNING = (
    "! A new release of gh is available: 2.62.0 -> 2.63.2\n"
    f"{TOO_MANY}"
)
WRAPPED_MULTILINE = (
    "failed to run git: \n"
    f"failed to merge pull request: {GATEWAY_TIMEOUT}"
)


@pytest.mark.parametrize(
    ("stderr", "status"),
    [
        (BAD_GATEWAY, 502),
        (GATEWAY_TIMEOUT, 504),
        (TOO_MANY, 429),
        (NOT_ACCESSIBLE, 403),
        (UNPROCESSABLE, 422),
        (f"\n  {BAD_GATEWAY}\n", 502),
        # Sixth critique: real ``gh`` stderr rarely STARTS with the
        # status. It wraps it in its own sentence, prints it as a
        # trailing ``(HTTP <status>)``, or puts a line before it. Anchored
        # at byte 0, every one of these lost the status and fell back to
        # "405 with a message" -- terminal on the FIRST attempt.
        (WRAPPED, 502),
        (SUFFIXED, 403),
        (AFTER_A_WARNING, 429),
        (WRAPPED_MULTILINE, 504),
    ],
)
def test_a_failed_merge_answers_the_http_status_gh_printed(
    stderr: str, status: int
) -> None:
    runner = Runner([completed(returncode=1, stderr=stderr), completed(stdout=view())])

    response = merge(runner)

    assert response.status == status
    # ``gh``'s output reaches the message whitespace-collapsed, whole.
    assert response.payload == {
        "message": "gh pr merge exited 1: " + " ".join(stderr.split())
    }


@pytest.mark.parametrize(
    "stderr",
    [
        POLICY,
        NOT_MERGEABLE_GRAPHQL,
        NO_PERMISSION_GRAPHQL,
        f"HTTP 5020: not a status ({NOT_MERGEABLE_GRAPHQL})",
        f"HTTP 302: not a client or server error ({NOT_MERGEABLE_GRAPHQL})",
        f"HTTP 409: Conflict ({GRAPHQL})",  # 409 means "the head moved"; it did not
    ],
)
def test_an_answer_with_no_http_status_is_a_405_with_the_message(
    stderr: str,
) -> None:
    """GitHub's GraphQL answer, or ``gh``'s own "is not mergeable:" refusal
    from its read: an answer, so a 405 the client ends on the first merge."""

    runner = Runner([completed(returncode=1, stderr=stderr), completed(stdout=view())])

    response = merge(runner)

    assert response.status == 405
    assert response.payload == {"message": f"gh pr merge exited 1: {stderr}"}


@pytest.mark.parametrize(
    "stderr",
    [
        CONNECTION_RESET,
        TLS_TIMEOUT,
        GRAPHQL_SERVER_ERROR,
        "unexpected EOF",
        "unknown flag: --match-head-commit",
    ],
)
def test_a_failure_that_is_no_answer_is_an_ambiguous_502(stderr: str) -> None:
    """INFRA-478 (critique F-gh): no status and no answer from GitHub -- a
    connection lost after send, a TLS timeout, GitHub's generic GraphQL
    server error -- may hide a merge that reached GitHub. A 502, which the
    client waits on, never a definitive 405."""

    runner = Runner([completed(returncode=1, stderr=stderr), completed(stdout=view())])

    response = merge(runner)

    assert response.status == 502
    assert response.payload == {
        "message": "gh pr merge exited 1: " + " ".join(stderr.split())
    }


@pytest.mark.parametrize(
    "result",
    [
        completed(returncode=1),
        completed(returncode=1, stderr=" \n"),
        completed(returncode=0, stdout="✓ Merged pull request #4031"),
    ],
)
def test_a_merge_gh_did_not_refuse_in_words_is_a_405_with_no_message(
    result: Any,
) -> None:
    """The client ends a 405 THAT CARRIES A MESSAGE on the first attempt.
    ``gh`` exiting 0, or failing without a word, named no refusal: the
    405 carries no message, which the client waits on for one lease."""

    runner = Runner([result, completed(stdout=view())])

    response = merge(runner)

    assert (response.status, response.payload) == (405, {})


class FailingGh:
    """A ``gh`` whose every ``pr merge`` fails the same way while the pull
    request stays open and unmerged at the reviewed head."""

    def __init__(self, stderr: str) -> None:
        self.stderr = stderr
        self.merges = 0

    def __call__(self, arguments: Any, **kwargs: Any) -> Any:
        if arguments[1:3] == ["pr", "view"]:
            return completed(stdout=view())
        assert arguments[1:3] == ["pr", "merge"]
        self.merges += 1
        return completed(returncode=1, stderr=self.stderr)


class Clock:
    def __init__(self) -> None:
        from datetime import UTC, datetime

        self.value = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)

    def now(self) -> Any:
        return self.value

    def advance(self, seconds: float) -> None:
        from datetime import timedelta

        self.value += timedelta(seconds=seconds)


@pytest.fixture
def database(tmp_path: Any) -> Any:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def client_over_gh(database: Any, clock: Clock, gh: FailingGh) -> Any:
    """The REAL ``GitHubClient`` and merge-effect journal, merging through
    this transport; one call is one lease cycle's merge attempt."""

    journal = MergeEffectJournal(database, now=clock.now, lease_seconds=300)
    adapter = GhCliMergeTransport(GH, runner=gh)
    client = GitHubClient(transport=adapter, merge_transport=adapter, journal=journal)

    def attempt() -> Any:
        return client.merge(
            REPOSITORY,
            NUMBER,
            expected_head_sha=HEAD,
            expected_head_ref="feature/eng-403",
            expected_base="main",
            effect_id="merge:eng-403",
        )

    return journal, attempt


@pytest.mark.parametrize(
    "stderr",
    [
        BAD_GATEWAY,
        GATEWAY_TIMEOUT,
        TOO_MANY,
        RATE_LIMITED,
        SUBMITTED_TOO_QUICKLY,
        CONNECTION_RESET,
        TLS_TIMEOUT,
        GRAPHQL_SERVER_ERROR,
    ],
)
def test_the_client_waits_on_a_transient_gh_failure_however_long_it_lasts(
    database: Any, stderr: str
) -> None:
    """I2: a GitHub incident seen through ``gh`` is the same wait it is
    through httpx -- six lease cycles, one merge command each, never
    ``MergeBlocked``."""

    clock, gh = Clock(), FailingGh(stderr)
    journal, attempt = client_over_gh(database, clock, gh)

    for cycle in range(6):
        with pytest.raises(MergeOutcomePending, match="via gh"):
            attempt()
        assert gh.merges == cycle + 1
        assert journal.get("merge:eng-403").state == "attempted"
        clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)


@pytest.mark.parametrize("stderr", [NOT_ACCESSIBLE, UNPROCESSABLE])
def test_the_client_ends_a_definitive_gh_refusal_on_the_first_merge(
    database: Any, stderr: str
) -> None:
    """INFRA-478: ``gh`` printed GitHub's own 403/422 -- GitHub answered
    and refused, so the first merge ends it and releases the row."""

    clock, gh = Clock(), FailingGh(stderr)
    journal, attempt = client_over_gh(database, clock, gh)

    with pytest.raises(MergeBlocked, match=r"Resource not accessible|Required status"):
        attempt()

    assert gh.merges == 1
    assert journal.get("merge:eng-403").state == "pending"


@pytest.mark.parametrize(
    ("stderr", "words"),
    [
        (POLICY, "base branch policy prohibits"),
        (NOT_MERGEABLE_GRAPHQL, "Pull request is not mergeable"),
        (NO_PERMISSION_GRAPHQL, "correct permissions"),
    ],
)
def test_the_client_ends_ghs_own_refusal_on_the_first_merge(
    database: Any, stderr: str, words: str
) -> None:
    """No HTTP status, but an answer: ``gh``'s own refusal or GitHub's
    GraphQL one is the 405 message, and the client ends it at once."""

    clock, gh = Clock(), FailingGh(stderr)
    journal, attempt = client_over_gh(database, clock, gh)

    with pytest.raises(MergeBlocked, match=words):
        attempt()

    assert gh.merges == 1
    assert journal.get("merge:eng-403").state == "pending"


def test_the_client_waits_one_lease_on_a_gh_failure_with_no_words(
    database: Any,
) -> None:
    clock, gh = Clock(), FailingGh("")
    _journal, attempt = client_over_gh(database, clock, gh)

    with pytest.raises(MergeOutcomePending):
        attempt()
    clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 1)
    with pytest.raises(MergeBlocked):
        attempt()

    assert gh.merges == 2


# -- the read itself --------------------------------------------------------


def test_the_read_maps_gh_into_the_rest_shape_the_client_parses() -> None:
    runner = Runner([completed(stdout=view())])

    response = transport(runner).request("GET", PULL_PATH)

    assert response.status == 200
    assert response.payload["state"] == "open"
    assert response.payload["merged"] is False
    assert response.payload["mergeable"] is True
    assert response.payload["head"] == {
        "sha": HEAD,
        "ref": "feature/eng-403",
        "repo": {"full_name": REPOSITORY},
    }
    assert response.payload["base"]["ref"] == "main"


def test_an_unknown_graphql_mergeable_is_not_a_boolean() -> None:
    """M4: gh's GraphQL ``mergeable`` reads UNKNOWN for a while after any
    push. It maps to ``None``, which the client's own pre-merge gate
    (INFRA-498) gives one bounded re-read before reporting a
    self-resolving ``deferred`` wait if it is still unresolved -- one
    more reason httpx is the default."""

    runner = Runner([completed(stdout=view(mergeable="UNKNOWN"))])

    response = transport(runner).request("GET", PULL_PATH)

    assert response.payload["mergeable"] is None


def test_an_authentication_failure_on_the_read_is_a_typed_error() -> None:
    runner = Runner(
        [
            completed(
                returncode=4,
                stderr=f"gh auth: HTTP 401 Bad credentials ({TOKEN})",
            )
        ]
    )

    with pytest.raises(GitHubError) as raised:
        transport(runner).request("GET", PULL_PATH)

    assert "gh pr view exited 4" in str(raised.value)
    assert TOKEN not in str(raised.value)


@pytest.mark.parametrize("stdout", ["not json at all", "[1, 2]", ""])
def test_malformed_read_output_is_a_typed_error_not_a_merge_answer(
    stdout: str,
) -> None:
    runner = Runner([completed(stdout=stdout)])

    with pytest.raises(GitHubError, match="did not print"):
        transport(runner).request("GET", PULL_PATH)


def test_a_timed_out_call_is_a_typed_error() -> None:
    runner = Runner([subprocess.TimeoutExpired(cmd=[GH], timeout=180.0)])

    with pytest.raises(GitHubError, match="timed out after 180s"):
        merge(runner)


def test_every_call_finishes_inside_one_merge_attempt_lease() -> None:
    """The merge, this adapter's own read and the client's re-read of a
    refused merge all happen under ONE `attempted` lease -- strictly, for
    THIS transport only."""

    assert (
        GH_MERGE_TIMEOUT_SECONDS + 2 * GH_READ_TIMEOUT_SECONDS
        < MERGE_OUTCOME_WAIT_SECONDS
    )


def test_the_httpx_transports_worst_case_is_the_whole_lease() -> None:
    """INFRA-403 (M1): the default transport reads with the same budget
    it writes with, so its merge plus the classifier's re-read is exactly
    the lease, never shorter. Stated, not worked around: the only write
    that can follow the re-read is a token-guarded release a reclaimed
    row ignores."""

    assert (
        GITHUB_HTTP_TIMEOUT.read is not None
        and 2 * GITHUB_HTTP_TIMEOUT.read == MERGE_OUTCOME_WAIT_SECONDS
    )


def test_an_unrunnable_gh_is_a_typed_error() -> None:
    runner = Runner([OSError("No such file or directory")])

    with pytest.raises(GitHubError, match="gh could not be run"):
        transport(runner).request("GET", PULL_PATH)


def test_an_empty_executable_is_refused_at_construction() -> None:
    with pytest.raises(ValueError, match="gh executable path is required"):
        GhCliMergeTransport("")


# -- composition ------------------------------------------------------------


def test_the_merge_transport_is_httpx_by_default_and_gh_only_on_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C3: the production composition (``build_merge_flow`` ->
    ``gh_merge_transport(base_env)`` -> ``GitHubClient(merge_transport=
    ...)``). ``None`` is httpx: ``GitHubClient`` falls back to its own
    transport."""

    monkeypatch.setattr(merge_flow, "resolve_gh_executable", lambda base_env: GH)
    path = {"PATH": "/opt/homebrew/bin"}

    assert merge_flow.gh_merge_transport(path) is None
    assert (
        merge_flow.gh_merge_transport({**path, "HARNESS_MERGE_TRANSPORT": ""}) is None
    )
    assert (
        merge_flow.gh_merge_transport({**path, "HARNESS_MERGE_TRANSPORT": "httpx"})
        is None
    )
    selected = merge_flow.gh_merge_transport({**path, "HARNESS_MERGE_TRANSPORT": "gh"})
    assert isinstance(selected, GhCliMergeTransport)
    # I3: which one merged is durable, not guessed from the environment.
    # ``merge_transport_name`` reads nothing else, so the client's two
    # collaborators are stand-ins here.
    journal: Any = object()
    httpx_like: Any = object()
    assert (
        GitHubClient(
            transport=httpx_like, journal=journal, merge_transport=None
        ).merge_transport_name
        == "httpx"
    )
    assert (
        GitHubClient(
            transport=httpx_like, journal=journal, merge_transport=selected
        ).merge_transport_name
        == "gh"
    )


def test_gh_is_not_selected_when_it_is_not_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing ``gh`` leaves the merge on httpx -- no fail-closed
    state, nothing to clear."""

    monkeypatch.setattr(merge_flow, "resolve_gh_executable", lambda base_env: None)

    assert merge_flow.gh_merge_transport({"HARNESS_MERGE_TRANSPORT": "gh"}) is None
