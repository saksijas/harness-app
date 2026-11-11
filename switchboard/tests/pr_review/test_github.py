"""pr_review GitHub layer: reads ride out a brief outage; writes never retry."""

from __future__ import annotations

import json
from collections.abc import Sequence

import pytest

from switchboard.pr_review import github as gh_module
from switchboard.pr_review.github import GhGitHub, GhResult, GitHubError, PrRef
from switchboard.pr_review.markers import marker_line

REF = PrRef("Acme", "loans", 4753)
SHA = "a" * 40
PULL = {
    "title": "t",
    "body": "",
    "user": {"login": "a"},
    "head": {"sha": "h", "ref": "hr"},
    "base": {"sha": "b", "ref": "br"},
    "state": "open",
}


class Script:
    def __init__(self, *results: GhResult) -> None:
        self.results = list(results)
        self.calls: list[list[str]] = []
        self.stdins: list[str | None] = []

    def __call__(self, argv: Sequence[str], stdin: str | None) -> GhResult:
        self.calls.append(list(argv))
        self.stdins.append(stdin)
        return self.results.pop(0)


def fail(text: str, code: int = 1) -> GhResult:
    return GhResult(code, "", text)


def ok(payload: object) -> GhResult:
    return GhResult(0, json.dumps(payload), "")


def client(script: Script, sleeps: list[float] | None = None) -> GhGitHub:
    return GhGitHub(script, sleep=(sleeps if sleeps is not None else []).append)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_a_5xx_read_is_retried_until_it_succeeds(status: int) -> None:
    script = Script(fail(f"gh: HTTP {status}"), fail(f"gh: HTTP {status}"), ok(PULL))
    sleeps: list[float] = []
    pr = client(script, sleeps).pull(REF)
    assert pr.head_sha == "h"
    assert len(script.calls) == 3
    assert sleeps == [2.0, 4.0]


def test_a_gh_timeout_is_retried() -> None:
    script = Script(fail("gh timed out after 120s", code=124), ok({"login": "me"}))
    sleeps: list[float] = []
    assert client(script, sleeps).viewer() == "me"
    assert sleeps == [2.0]


def test_a_persistent_503_fails_after_three_tries() -> None:
    script = Script(*(fail("gh: HTTP 503") for _ in range(3)))
    with pytest.raises(GitHubError) as raised:
        client(script).pull(REF)
    assert raised.value.status == 503 and raised.value.transient
    assert len(script.calls) == 3


@pytest.mark.parametrize("text", ["gh: Not Found (HTTP 404)", "gh: HTTP 401", "boom"])
def test_a_non_transient_read_failure_is_not_retried(text: str) -> None:
    script = Script(fail(text))
    sleeps: list[float] = []
    with pytest.raises(GitHubError):
        client(script, sleeps).pull(REF)
    assert len(script.calls) == 1 and sleeps == []


def test_paginated_reads_retry() -> None:
    page = [{"filename": "a.py", "status": "modified"}]
    script = Script(fail("gh: HTTP 502"), ok([page]))
    assert [f.path for f in client(script).files(REF)] == ["a.py"]


def test_the_review_post_is_never_retried() -> None:
    script = Script(fail("gh: HTTP 503"), ok({"id": 1}))
    sleeps: list[float] = []
    with pytest.raises(GitHubError):
        client(script, sleeps).submit_review(REF, commit_id="h", body="b", comments=[])
    assert len(script.calls) == 1 and sleeps == []


def test_submit_review_pins_commit_id_to_reviewed_sha() -> None:
    # The head moved after the review; the post still names the reviewed sha.
    script = Script(ok({"id": 9, "html_url": "u"}))
    rid, url = client(script).submit_review(
        REF, commit_id=SHA, body="b", comments=[{"path": "a", "line": 1, "body": "c"}]
    )
    assert (rid, url) == (9, "u")
    assert len(script.calls) == 1
    sent = json.loads(script.stdins[0] or "")
    assert sent["commit_id"] == SHA and sent["event"] == "COMMENT"


def _review(rid: int, body: str) -> dict[str, object]:
    return {"id": rid, "user": {"login": "x"}, "body": body, "html_url": f"u{rid}"}


def test_find_marked_review_matches_both_markers() -> None:
    new = marker_line(SHA, "abc123")
    legacy = f"<!-- harness-pr-review sha={SHA} release=def456 -->"
    other = marker_line("b" * 40, "abc123")
    reviews = [_review(1, other), _review(2, "hi\n" + new), _review(3, legacy)]
    me = ok({"login": "x"})  # the posting login wrote them (077 F15)
    found = client(Script(ok([reviews]), me)).find_marked_review(REF, SHA, "abc123")
    assert found is not None and found.id == 2
    found = client(Script(ok([reviews]), me)).find_marked_review(REF, SHA, "def456")
    assert found is not None and found.id == 3
    assert client(Script(ok([reviews]))).find_marked_review(REF, SHA, "zzz") is None


def test_own_pr_posts_comment_even_with_verdict() -> None:
    script = Script(ok([[]]), ok({"id": 5, "html_url": "u"}))
    client(script).post_review(
        REF,
        commit_id=SHA,
        release="abc",
        body="b",
        body_without_inline="b2",
        comments=[],
        event="APPROVE",
        own_pr=True,
    )
    assert json.loads(script.stdins[1] or "")["event"] == "COMMENT"


def test_verdict_event_is_kept_on_someone_elses_pr() -> None:
    script = Script(ok([[]]), ok({"id": 5}))
    client(script).post_review(
        REF, commit_id=SHA, release="abc", body="b", body_without_inline="b2",
        comments=[], event="REQUEST_CHANGES",
    )  # fmt: skip
    assert json.loads(script.stdins[1] or "")["event"] == "REQUEST_CHANGES"


def test_422_anchor_retry_puts_findings_in_body() -> None:
    script = Script(
        ok([[]]),
        fail("gh: Unprocessable (HTTP 422)"),
        ok({"id": 7, "html_url": "u"}),
    )
    rid, _, inline = client(script).post_review(
        REF,
        commit_id=SHA,
        release="abc",
        body="inline body",
        body_without_inline="full body",
        comments=[{"path": "a", "line": 99, "body": "c"}],
    )
    assert rid == 7 and inline is False
    second = json.loads(script.stdins[2] or "")
    assert second["body"] == "full body" and second["comments"] == []
    assert second["commit_id"] == SHA


def test_a_non_422_failure_is_not_retried() -> None:
    script = Script(ok([[]]), fail("gh: HTTP 403"))
    with pytest.raises(GitHubError):
        client(script).post_review(
            REF, commit_id=SHA, release="a", body="b", body_without_inline="c",
            comments=[{"path": "a", "line": 1, "body": "c"}],
        )  # fmt: skip
    assert len(script.calls) == 2


def test_an_already_posted_review_is_replayed_not_reposted() -> None:
    script = Script(ok([[_review(4, marker_line(SHA, "abc"))]]), ok({"login": "x"}))
    rid, url, _ = client(script).post_review(
        REF,
        commit_id=SHA,
        release="abc",
        body="b",
        body_without_inline="c",
        comments=[],
    )
    # the reviews read and the login check; no POST
    assert (rid, url) == (4, "u4") and len(script.calls) == 2


@pytest.mark.real_tools  # the real make_runner over a replaced subprocess.run
def test_runner_uses_the_daemon_gh_login(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    from switchboard.core.github import GitHubAuth

    seen: dict[str, object] = {}

    class Done:
        returncode = 0
        stdout = "{}"
        stderr = ""

    def fake_run(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        return Done()

    monkeypatch.setenv("GH_TOKEN", "leak")
    monkeypatch.setattr(gh_module.subprocess, "run", fake_run)
    run = gh_module.make_runner(GitHubAuth("/bin/gh", tmp_path))
    assert run(["api", "user"], None).code == 0
    env = seen["env"]
    assert isinstance(env, dict)
    assert env["GH_CONFIG_DIR"] == str(tmp_path) and "GH_TOKEN" not in env
    assert seen["argv"] == ["/bin/gh", "api", "user"]


def test_default_runner_fails_closed_without_a_login() -> None:
    assert gh_module._unconfigured(["api", "user"], None).code == 127


def test_error_text_never_carries_raw_gh_output() -> None:
    token = "ghp_" + "A" * 36
    stderr = f"gh: Validation Failed (HTTP 422) Authorization: token {token}"
    stdout = json.dumps({"message": "Pull request review thread line is invalid"})
    script = Script(GhResult(1, stdout, stderr))
    with pytest.raises(GitHubError) as raised:
        client(script).submit_review(REF, commit_id=SHA, body="b", comments=[])
    text = str(raised.value)
    assert token not in text and "Authorization" not in text and stderr not in text
    assert "422" in text and "review thread line is invalid" in text
    assert raised.value.status == 422


def test_error_text_without_a_body_is_a_fixed_phrase() -> None:
    script = Script(GhResult(1, "", "boom ghp_secret"))
    with pytest.raises(GitHubError) as raised:
        client(script).pull(REF)
    assert "ghp_secret" not in str(raised.value) and "exit 1" in str(raised.value)


# -- 077 F13: the head marker survives hygiene and the 422 body-only fallback -------


def test_the_marker_survives_hygiene_and_the_body_only_fallback() -> None:
    from switchboard.pr_review.github import head_marker
    from switchboard.pr_review.markers import finding_marker
    from switchboard.workflow.plain_text import hygiene

    release = "0123456789abcdef"
    # typographic characters hygiene rewrites, around the markers
    body = (
        "🤖 **Switchboard PR review** — a review; it’s fine…\n\n"  # noqa: RUF001
        f"{finding_marker('f1')}\n**Finding** – details\n\n"  # noqa: RUF001
        f"{marker_line(SHA, release)}"
    )
    assert head_marker(hygiene(body)) == (SHA, release)
    assert finding_marker("f1") in hygiene(body)
    script = Script(
        ok([]),  # no review of this head yet
        GhResult(1, json.dumps({"message": "Line could not be resolved"}), "HTTP 422"),
        ok({"id": 9, "html_url": "u/9"}),
    )
    review_id, _, inline = client(script).post_review(
        REF, commit_id=SHA, release=release, body=body,
        body_without_inline=body + "\n\n- finding moved into the body",
        comments=[{"path": "a.ts", "line": 1, "body": "F1"}],
    )  # fmt: skip
    assert (review_id, inline) == (9, False)
    posted = [json.loads(s) for s in script.stdins if s]
    assert len(posted) == 2
    for payload in posted:
        assert head_marker(payload["body"]) == (SHA, release)
    assert posted[1]["comments"] == []


def test_post_review_ignores_a_marker_by_another_user() -> None:
    release = "0123456789abcdef"
    planted = {
        "id": 5, "user": {"login": "pr-author"}, "html_url": "u/5",
        "body": f"x\n{marker_line(SHA, release)}",
    }  # fmt: skip
    script = Script(
        ok([[planted]]),
        ok({"login": "sb-bot"}),
        ok({"id": 9, "html_url": "u/9"}),
    )
    review_id, _, _ = client(script).post_review(
        REF, commit_id=SHA, release=release, body="b", body_without_inline="b",
        comments=[],
    )  # fmt: skip
    assert review_id == 9  # posted: the planted marker is not the bot's
