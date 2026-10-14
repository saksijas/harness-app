"""P2 Task 1: table tests for the read-only PR reader (pure parsing only).

Failure modes, written before the code:

1. Hidden errors: a failing `gh` read (exit 1, junk, timeout) is returned as
   empty data instead of raising a typed ReadError.
2. First page only: two concatenated NDJSON pages are read as one page.
3. Late checks: "no checks reported" or exit 8 (pending) read as an error, or
   an empty/pending check list reads as "passed".
4. Junk JSON: an unparseable reply, or a check with an unknown bucket, is
   accepted.
5. Rate limit read as an error: a 403/429 with retry-after, or the primary and
   secondary limit texts, count as a failure (and toward parking).
"""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from switchboard.core.github import CmdResult, GitHubAuth
from switchboard.prwatch import gh_reads as g

NOW = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
AUTH = GitHubAuth("gh", Path("/nonexistent-gh-config"))


def check(name: str, bucket: str) -> g.Check:
    return g.Check(name, bucket, "ci")  # type: ignore[arg-type]


def read(kind: str, required: list[g.Check], all_: list[g.Check]) -> g.ChecksRead:
    return g.ChecksRead(kind, tuple(required), tuple(all_))  # type: ignore[arg-type]


# --- error table -----------------------------------------------------------


def test_exit_124_is_timeout():
    err = g.classify_gh_failure(124, "")
    assert isinstance(err, g.ReadError) and err.kind == "timeout"


@pytest.mark.parametrize(
    "stderr",
    [
        "gh: API rate limit exceeded for user ID 1. (HTTP 403)",
        "You have exceeded a secondary rate limit. (HTTP 403)",
        "HTTP 429: slow down\nretry-after: 90",
        "HTTP 403: Forbidden\nx-ratelimit-reset: 1791979200",
    ],
)
def test_rate_limits(stderr: str):
    err = g.classify_gh_failure(1, stderr, now=NOW)
    assert isinstance(err, g.RateLimited)
    assert err.retry_at > NOW


def test_rate_limit_retry_at_values():
    reset = int((NOW + timedelta(minutes=5)).timestamp())
    e = g.classify_gh_failure(1, f"HTTP 403\nx-ratelimit-reset: {reset}", now=NOW)
    assert isinstance(e, g.RateLimited) and e.retry_at == NOW + timedelta(minutes=5)
    e = g.classify_gh_failure(1, "HTTP 429\nretry-after: 90", now=NOW)
    assert isinstance(e, g.RateLimited) and e.retry_at == NOW + timedelta(seconds=90)
    e = g.classify_gh_failure(1, "API rate limit exceeded", now=NOW)
    assert isinstance(e, g.RateLimited) and e.retry_at == NOW + timedelta(minutes=15)


def test_plain_403_is_not_a_rate_limit():
    err = g.classify_gh_failure(1, "HTTP 403: Resource not accessible", now=NOW)
    assert isinstance(err, g.ReadError) and err.kind == "failed"


@pytest.mark.parametrize("stderr", ["HTTP 401: Unauthorized", "Bad credentials"])
def test_auth(stderr: str):
    err = g.classify_gh_failure(1, stderr)
    assert isinstance(err, g.ReadError) and err.kind == "auth"


@pytest.mark.parametrize(
    "stderr",
    ["HTTP 404: Not Found", "Could not resolve to a PullRequest with the number of 9"],
)
def test_not_found(stderr: str):
    err = g.classify_gh_failure(1, stderr)
    assert isinstance(err, g.ReadError) and err.kind == "not_found"


def test_other_failure_never_echoes_stderr():
    err = g.classify_gh_failure(1, "HTTP 500: token ghp_SECRET1234567890abcdef")
    assert isinstance(err, g.ReadError) and err.kind == "failed"
    assert "ghp_" not in str(err) and "SECRET" not in repr(err.args)
    assert len(str(err)) <= 220


# --- runner-driven rows ------------------------------------------------------


def run(coro):
    return asyncio.run(coro)


def runner_for(*results: CmdResult):
    calls: list[list[str]] = []
    queue = list(results)

    async def runner(argv, env, timeout):
        calls.append(list(argv))
        return queue.pop(0)

    return runner, calls


def test_checks_none_is_not_an_error():
    r, _ = runner_for(CmdResult(1, "", "no checks reported on the 'x' branch"))
    got = run(g.pr_checks(AUTH, "o/r", 1, runner=r))
    assert got.kind == "none" and got.all == () and got.required == ()
    assert g.classify_checks(got) == "none"


def test_checks_exit_8_is_pending_not_an_error():
    body = '[{"name":"t","bucket":"pending","workflow":"ci"}]'
    r, calls = runner_for(
        CmdResult(8, body, ""),
        CmdResult(1, "", "no required checks reported on the 'x' branch"),
    )
    got = run(g.pr_checks(AUTH, "o/r", 1, runner=r))
    assert got.kind == "pending" and got.all == (check("t", "pending"),)
    assert got.required == ()
    assert calls[1][-1] == "--required"
    assert g.classify_checks(got) == "pending"


def test_checks_junk_and_unknown_bucket():
    r, _ = runner_for(CmdResult(0, "<html>", ""))
    with pytest.raises(g.ReadError) as e:
        run(g.pr_checks(AUTH, "o/r", 1, runner=r))
    assert e.value.kind == "junk"
    r, _ = runner_for(
        CmdResult(0, '[{"name":"t","bucket":"weird","workflow":"ci"}]', "")
    )
    with pytest.raises(g.ReadError) as e:
        run(g.pr_checks(AUTH, "o/r", 1, runner=r))
    assert e.value.kind == "junk"


def test_view_failures_are_typed():
    for res, kind in [
        (CmdResult(124, "", "", timed_out=True), "timeout"),
        (CmdResult(1, "", "HTTP 404: Not Found"), "not_found"),
        (CmdResult(0, "not json", ""), "junk"),
        (CmdResult(0, "{}", ""), "junk"),
    ]:
        r, _ = runner_for(res)
        with pytest.raises(g.ReadError) as e:
            run(g.pr_state(AUTH, "o/r", 1, runner=r))
        assert e.value.kind == kind


def test_rate_limit_raises_rate_limited():
    r, _ = runner_for(CmdResult(1, "", "API rate limit exceeded"))
    with pytest.raises(g.RateLimited):
        run(g.pr_state(AUTH, "o/r", 1, runner=r))


def test_page_two_failure_raises_and_returns_nothing():
    page1 = (
        '{"kind":"issue_comment","gh_id":1,"author":"a","association":"NONE",'
        '"body":"b","created_at":"2026-01-01T00:00:00Z"}\n'
    )
    r, _ = runner_for(CmdResult(1, page1, "HTTP 502"))
    with pytest.raises(g.ReadError):
        run(g.pr_items(AUTH, "o/r", 1, runner=r))


# --- classify_checks -------------------------------------------------------


def test_classify_checks_table():
    assert g.classify_checks(read("none", [], [])) == "none"
    assert g.classify_checks(read("read", [], [])) == "none"
    assert g.classify_checks(read("pending", [], [check("a", "pass")])) == "pending"
    assert (
        g.classify_checks(
            read("read", [], [check("a", "pass"), check("b", "skipping")])
        )
        == "passed"
    )
    # required failing while the others pass
    assert (
        g.classify_checks(
            read("read", [check("r", "fail")], [check("r", "fail"), check("a", "pass")])
        )
        == "failed"
    )
    # an optional failure does not count once required checks exist
    assert (
        g.classify_checks(
            read("read", [check("r", "pass")], [check("r", "pass"), check("a", "fail")])
        )
        == "passed"
    )
    assert (
        g.classify_checks(read("read", [], [check("a", "pass"), check("b", "cancel")]))
        == "failed"
    )
    assert (
        g.classify_checks(
            read("pending", [], [check("a", "pass"), check("b", "pending")])
        )
        == "pending"
    )
    assert (
        g.classify_checks(read("read", [], [check("a", "fail"), check("b", "pending")]))
        == "failed"
    )


# --- parse_pr_url ----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "https://github.com/o/r/pull/12",
        "o/r#12",
        "https://github.com/o/r/pull/12/files",
        "  https://github.com/o/r/pull/12  ",
    ],
)
def test_parse_pr_url(text: str):
    assert g.parse_pr_url(text) == ("o/r", 12)


@pytest.mark.parametrize(
    "text",
    [
        "javascript:alert(1)",
        "https://evil.com/o/r/pull/12",
        "o/r#0",
        "o/r#x",
        "",
        "o/r",
    ],
)
def test_parse_pr_url_rejects(text: str):
    with pytest.raises(ValueError):
        g.parse_pr_url(text)


# --- NDJSON ----------------------------------------------------------------


def test_ndjson_two_pages_concatenate():
    a = '{"gh_id":1}\n{"gh_id":2}\n'
    b = '{"gh_id":3}\n'
    assert [o["gh_id"] for o in g.parse_ndjson(a + b)] == [1, 2, 3]
    assert g.parse_ndjson("") == []
    with pytest.raises(g.ReadError) as e:
        g.parse_ndjson(a + "{not json}\n")
    assert e.value.kind == "junk"
    with pytest.raises(g.ReadError):
        g.parse_ndjson("[1,2]\n")


# --- allowlist -------------------------------------------------------------


def test_allowlist_refuses_anything_else():
    r, calls = runner_for()
    for bad in (
        ["pr", "comment", "1", "--repo", "o/r"],
        ["pr", "view", "1", "--repo", "o/r", "--json", "body"],
        ["api", "-X", "POST", "repos/o/r/issues/1/comments"],
        ["api", "repos/o/r/pulls/1"],
    ):
        with pytest.raises(ValueError):
            g.check_argv(bad)
    for slug in ("o/r; rm", "../..", "./..", "o/..", "../r"):
        with pytest.raises(ValueError):
            run(g.pr_state(AUTH, slug, 1, runner=r))
    with pytest.raises(ValueError):
        run(g.compare(AUTH, "o/r", "-x", "main", runner=r))
    assert calls == []


# --- the module against the extended fake gh -------------------------------

import json  # noqa: E402
import sys  # noqa: E402

FAKE = Path(__file__).parent / "fakes" / "fake_gh.py"
SLUG = "o/r"
SHA = "a" * 40


def fake_world(tmp_path: Path, **state):
    (tmp_path / "fake_state.json").write_text(json.dumps(state))

    async def runner(argv, env, timeout):
        import subprocess

        p = subprocess.run(
            [sys.executable, str(FAKE), *argv[1:]],
            env={"GH_CONFIG_DIR": str(tmp_path), "PATH": "/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
        )
        return CmdResult(p.returncode, p.stdout, p.stderr)

    return runner, AUTH


def comment(i: int) -> dict:
    return {
        "gh_id": i,
        "author": "alice",
        "association": "MEMBER",
        "body": f"c{i}",
        "created_at": "2026-10-14T00:00:00Z",
    }


def row(**over) -> dict:
    base = {
        "number": 7,
        "url": f"https://github.com/{SLUG}/pull/7",
        "state": "OPEN",
        "headRefOid": SHA,
        "baseRefName": "main",
        "headRefName": "feat",
        "author": {"login": "sb-bot"},
        "isDraft": False,
        "mergedAt": None,
        "files": [{"path": "a.py"}, {"path": "b.py"}],
        "issue_comments": [comment(i) for i in range(1, 6)],
        "review_comments": [
            {**comment(10), "path": "a.py", "line": 3, "commit_id": SHA}
        ],
        "reviews": [
            {**comment(20), "review_state": "CHANGES_REQUESTED", "commit_id": SHA}
        ],
        "checks": "none",
    }
    return {**base, **over}


def test_fake_reads_every_page_and_all_kinds(tmp_path):
    r, a = fake_world(tmp_path, pr_reads={f"{SLUG}#7": row()})
    st = run(g.pr_state(a, SLUG, 7, runner=r))
    assert (st.state, st.head_sha, st.author, st.merged_at) == (
        "OPEN",
        SHA,
        "sb-bot",
        None,
    )
    items = run(g.pr_items(a, SLUG, 7, runner=r))
    assert [i.gh_id for i in items] == [1, 2, 3, 4, 5, 10, 20]
    assert [i.kind for i in items][-2:] == ["review_comment", "review"]
    assert items[-1].review_state == "CHANGES_REQUESTED"
    assert run(g.pr_files(a, SLUG, 7, runner=r)) == ["a.py", "b.py"]


@pytest.mark.parametrize(
    ("mode", "expect"),
    [("error", "failed"), ("junk", "junk"), ("auth", "auth"), ("timeout", None)],
)
def test_fake_page_two_fault_raises(tmp_path, mode, expect):
    r, a = fake_world(
        tmp_path,
        pr_reads={f"{SLUG}#7": row()},
        fail={"endpoint": "issue_comments", "page": 2, "mode": mode},
    )
    if mode == "timeout":  # the fake sleeps 120 s: simulate the runner's cut-off

        async def r(argv, env, timeout):
            return CmdResult(124, "", "", timed_out=True)

        expect = "timeout"
    with pytest.raises(g.ReadError) as e:
        run(g.pr_items(a, SLUG, 7, runner=r))
    assert e.value.kind == expect


def test_fake_rate_limit_page_two(tmp_path):
    r, a = fake_world(
        tmp_path,
        pr_reads={f"{SLUG}#7": row()},
        fail={"endpoint": "reviews", "page": 1, "mode": "rate_limit"},
        rate_limit_reset=int(datetime.now(UTC).timestamp()) + 300,
    )
    with pytest.raises(g.RateLimited):
        run(g.pr_items(a, SLUG, 7, runner=r))


def test_fake_checks_states(tmp_path):
    passing = [{"name": "t", "bucket": "pass", "workflow": "ci"}]
    cases = [
        ("none", "none"),
        ({"required": [], "all": passing}, "passed"),
        (
            {"required": [{**passing[0], "bucket": "pending"}], "all": passing},
            "pending",
        ),
        (
            {
                "required": [],
                "all": [*passing, {"name": "l", "bucket": "fail", "workflow": "ci"}],
            },
            "failed",
        ),
    ]
    for checks, want in cases:
        r, a = fake_world(tmp_path, pr_reads={f"{SLUG}#7": row(checks=checks)})
        assert g.classify_checks(run(g.pr_checks(a, SLUG, 7, runner=r))) == want


def test_fake_compare_and_cap(tmp_path):
    commits = [
        {
            "sha": f"{i:040x}",
            "message": f"m{i}",
            "parents": 1,
            "files": [{"path": "a", "patch": None}],
        }
        for i in range(1, 36)
    ]
    r, a = fake_world(tmp_path, compare={"old...new": commits})
    got = run(g.compare(a, SLUG, "old", "new", runner=r))
    assert len(got) == g.COMPARE_CAP and got[0].files == (("a", None),)
    assert got[0].parents == 1 and got[0].message == "m1"


def test_fake_read_only_world_allows_reads_and_logs_calls(tmp_path):
    r, a = fake_world(tmp_path, read_only=True, pr_reads={f"{SLUG}#7": row()})
    run(g.pr_items(a, SLUG, 7, runner=r))
    run(g.pr_checks(a, SLUG, 7, runner=r))
    state = json.loads((tmp_path / "fake_state.json").read_text())
    assert state.get("forbidden", []) == [] and len(state["calls"]) >= 4


def test_fake_unknown_pr_is_not_found(tmp_path):
    r, a = fake_world(tmp_path, pr_reads={})
    for coro in (g.pr_state(a, SLUG, 9, runner=r), g.pr_items(a, SLUG, 9, runner=r)):
        with pytest.raises(g.ReadError) as e:
            run(coro)
        assert e.value.kind == "not_found"
