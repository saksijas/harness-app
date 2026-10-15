"""P2b Task 2: table tests for the GitHub issues API (stub runner and fake gh).

Failure modes, written before the code:

1. Hidden errors: a failing read (rate limit, 401, 404, 5xx, timeout, junk) is
   returned as empty data, or as the wrong typed error.
2. A pull request in the issues list becomes a delivery.
3. Junk accepted: a non-string node id, or a URL outside
   https://github.com/<slug>/issues/ (a foreign repo, another host).
4. A silent cut: a 5th page of issues is read as complete; a 4th page of
   events is returned as if it were the whole history (it must be None).
5. Secret leak: stderr or a ghp_ token reaches an error text.
6. A second write: `create_comment` sends `-f body=...` (argv/shell-visible
   text), or any argv outside the issues allowlist runs (a PATCH, a label
   write, `issue close`, a non-allowlisted jq filter).
7. A lost answer on the POST (timeout, junk) is reported as a plain failure,
   so the caller posts a second comment instead of reconciling.
"""

import asyncio
import json
import shutil
import stat
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from switchboard.core.github import CmdResult, GitHubAuth
from switchboard.github_issues import api as a
from switchboard.github_issues.models import GhIssue
from switchboard.prwatch.gh_reads import RateLimited, ReadError

AUTH = GitHubAuth("gh", Path("/nonexistent-gh-config"))
SLUG = "octo/app"
CANARY = "ghp_CANARYCANARYCANARY123456"


def run(coro):
    return asyncio.run(coro)


def runner_for(*results: CmdResult):
    calls: list[list[str]] = []
    queue = list(results)

    async def runner(argv, env, timeout):
        calls.append(list(argv))
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return runner, calls


def api_for(*results: CmdResult):
    r, calls = runner_for(*results)
    return a.IssuesApi(AUTH, r), calls


def issue_obj(n: int = 7, **kw):
    base = {
        "node_id": f"I_{n}",
        "number": n,
        "url": f"https://github.com/{SLUG}/issues/{n}",
        "repository_url": f"https://api.github.com/repos/{SLUG}",
        "title": "t",
        "body": "b",
        "state": "open",
        "state_reason": None,
        "labels": ["switchboard"],
        "assignees": ["octo-op"],
        "updated_at": "2026-10-14T12:00:00Z",
        "is_pr": False,
    }
    return {**base, **kw}


def nd(*objs) -> str:
    return "\n".join(json.dumps(o) for o in objs) + "\n"


def comment_obj(i: int = 1, **kw):
    base = {
        "id": i,
        "author": "reporter",
        "association": "NONE",
        "body": "hi",
        "created_at": "2026-10-14T12:00:00Z",
        "url": f"https://github.com/{SLUG}/issues/7#issuecomment-{i}",
    }
    return {**base, **kw}


def event_obj(i: int = 1, **kw):
    base = {
        "id": i,
        "event": "labeled",
        "actor": "octo-op",
        "label": "switchboard",
        "created_at": "2026-10-14T12:00:00Z",
    }
    return {**base, **kw}


# --- every classify_gh_failure row, seen through IssuesApi -------------------

ROWS = [
    (CmdResult(1, "", "HTTP 403: API rate limit exceeded"), RateLimited, None),
    (CmdResult(1, "", "You have exceeded a secondary rate limit"), RateLimited, None),
    (CmdResult(1, "", "HTTP 429\nretry-after: 30"), RateLimited, None),
    (CmdResult(1, "", f"HTTP 401: Bad credentials {CANARY}"), ReadError, "auth"),
    (CmdResult(1, "", "HTTP 404: Not Found"), ReadError, "not_found"),
    (CmdResult(1, "", f"HTTP 500: {CANARY}"), ReadError, "failed"),
    (CmdResult(124, "", "", timed_out=True), ReadError, "timeout"),
    (CmdResult(0, "<html>no</html>", ""), ReadError, "junk"),
]

CALLS = {
    "list": lambda i: i.list_updated(
        SLUG, label="switchboard", assignee=None, since=None
    ),  # P2b Task 6: returns (issues, truncated)
    "issue": lambda i: i.issue(SLUG, 7),
    "comments": lambda i: i.comments(SLUG, 7),
    "events": lambda i: i.label_events(SLUG, 7),
    "repo": lambda i: i.repo_meta(SLUG),
    "viewer": lambda i: i.viewer_login(),
}


@pytest.mark.parametrize("name", sorted(CALLS))
@pytest.mark.parametrize("res,exc,kind", ROWS)
def test_failure_rows(name, res, exc, kind):
    api, _ = api_for(res)
    with pytest.raises(exc) as e:
        run(CALLS[name](api))
    if kind:
        assert e.value.kind == kind
    assert "ghp_" not in str(e.value) and CANARY not in repr(e.value.args)
    assert "CANARY" not in str(e.value)
    if isinstance(e.value, RateLimited):
        assert e.value.retry_at > datetime.now(UTC)


def test_user_exists_maps_404_only():
    api, _ = api_for(CmdResult(1, "", "HTTP 404: Not Found"))
    assert run(api.user_exists("ghost-user")) is False
    api, _ = api_for(CmdResult(0, nd({"login": "octo-op"}), ""))
    assert run(api.user_exists("octo-op")) is True
    api, _ = api_for(CmdResult(1, "", "HTTP 401: Bad credentials"))
    with pytest.raises(ReadError):
        run(api.user_exists("octo-op"))
    api, calls = api_for(CmdResult(0, "{}", ""))
    assert run(api.user_exists("not a login!")) is False and calls == []


# --- the list ------------------------------------------------------------------


def test_list_drops_pull_requests_and_maps_fields():
    out = nd(issue_obj(7), issue_obj(8, is_pr=True), issue_obj(9, labels=["a", "b"]))
    api, calls = api_for(CmdResult(0, out, ""))
    got, cut, end, _ = run(
        api.list_updated(
            SLUG, label="my label", assignee="octo-op", since="2026-10-14T11:00:00Z"
        )
    )
    assert cut is False and end == "2026-10-14T12:00:00Z"
    assert [i.number for i in got] == [7, 9]
    assert isinstance(got[0], GhIssue) and got[0].slug == SLUG
    assert got[1].labels == ("a", "b") and got[0].assignees == ("octo-op",)
    argv = calls[0]
    assert argv[1:3] == ["api", "--paginate"]
    url = argv[3]
    assert url.startswith(
        f"repos/{SLUG}/issues?state=open&labels=my%20label&assignee=octo-op&since="
    )
    assert url.endswith("&sort=updated&direction=asc&per_page=50")


def test_list_omits_absent_filters():
    api, calls = api_for(CmdResult(0, "", ""))
    got = run(api.list_updated(SLUG, label="x", assignee=None, since=None))
    assert (got.issues, got.truncated, got.end) == ([], False, None)
    assert "assignee" not in calls[0][3] and "since" not in calls[0][3]


# P2b Task 6 (ruling R14, round 2): past 4 pages the first 200 rows come
# back, plus the rest of the run that shares the 200th row's updated_at
def _at(n: int) -> str:
    return f"2026-10-14T{n // 3600:02d}:{n // 60 % 60:02d}:{n % 60:02d}Z"


def test_a_fifth_page_is_cut_to_four():
    four = nd(*[issue_obj(n, updated_at=_at(n)) for n in range(1, 201)])
    api, _ = api_for(CmdResult(0, four, ""))
    got = run(api.list_updated(SLUG, label="x", assignee=None, since=None))
    assert len(got.issues) == 200 and got.truncated is False and got.end == _at(200)
    five = nd(*[issue_obj(n, updated_at=_at(n)) for n in range(1, 202)])
    api, _ = api_for(CmdResult(0, five, ""))
    got = run(api.list_updated(SLUG, label="x", assignee=None, since=None))
    assert [i.number for i in got.issues] == list(range(1, 201))
    assert (got.truncated, got.end, got.tie) == (True, _at(200), 1)


def test_the_cut_keeps_a_tie_whole():
    rows = [issue_obj(n, updated_at=_at(n)) for n in range(1, 190)]
    rows += [issue_obj(n, updated_at=_at(500)) for n in range(190, 240)]
    rows += [issue_obj(240, updated_at=_at(600))]
    api, _ = api_for(CmdResult(0, nd(*rows), ""))
    got = run(api.list_updated(SLUG, label="x", assignee=None, since=None))
    assert [i.number for i in got.issues] == list(range(1, 240))
    assert (got.truncated, got.end, got.tie) == (True, _at(500), 50)


def test_pages_of_pull_requests_still_count():
    out = nd(*[issue_obj(n, is_pr=True, updated_at=_at(n)) for n in range(1, 202)])
    api, _ = api_for(CmdResult(0, out, ""))
    got = run(api.list_updated(SLUG, label="x", assignee=None, since=None))
    assert (got.issues, got.truncated, got.end) == ([], True, _at(200))


def test_issue_gone_or_transferred():
    api, _ = api_for(CmdResult(1, "", "HTTP 410: Gone"))
    with pytest.raises(ReadError) as e:
        run(api.issue(SLUG, 7))
    assert e.value.kind == "not_found"
    moved = issue_obj(7, repository_url="https://api.github.com/repos/octo/elsewhere")
    api, _ = api_for(CmdResult(0, json.dumps(moved), ""))
    with pytest.raises(ReadError) as e:
        run(api.issue(SLUG, 7))
    assert e.value.kind == "transferred"
    api, _ = api_for(CmdResult(0, "<html>no</html>", ""))
    with pytest.raises(ReadError) as e:
        run(api.issue(SLUG, 7))
    assert e.value.kind == "junk"


# end P2b Task 6


@pytest.mark.parametrize(
    "bad",
    [
        {"node_id": 12},
        {"node_id": None},
        {"url": "https://github.com/evil/other/issues/7"},
        {"url": "https://evil.example/octo/app/issues/7"},
        {"url": f"https://github.com/{SLUG}/pull/7"},
        {"repository_url": "https://api.github.com/repos/evil/other"},
        {"number": "7"},
        {"state": "weird"},
        {"labels": [1]},
        {"labels": "x"},
        {"title": None},
        {"updated_at": 5},
    ],
)
def test_junk_fields(bad):
    api, _ = api_for(CmdResult(0, nd(issue_obj(7, **bad)), ""))
    with pytest.raises(ReadError) as e:
        run(api.list_updated(SLUG, label="x", assignee=None, since=None))
    assert e.value.kind == "junk"
    api, _ = api_for(CmdResult(0, json.dumps(issue_obj(7, **bad)), ""))
    with pytest.raises(ReadError):
        run(api.issue(SLUG, 7))


def test_issue_checks_the_number_and_refuses_a_pull_request():
    api, _ = api_for(CmdResult(0, json.dumps(issue_obj(8)), ""))
    with pytest.raises(ReadError) as e:
        run(api.issue(SLUG, 7))
    assert e.value.kind == "junk"
    api, _ = api_for(CmdResult(0, json.dumps(issue_obj(7, is_pr=True)), ""))
    with pytest.raises(ReadError) as e:
        run(api.issue(SLUG, 7))
    assert e.value.kind == "not_found"
    api, _ = api_for(
        CmdResult(
            0, json.dumps(issue_obj(7, state_reason="completed", state="closed")), ""
        )
    )
    got = run(api.issue(SLUG, 7))
    assert got.state == "closed" and got.state_reason == "completed"
    assert got.node_id == "I_7" and got.repository_url.endswith(SLUG)


# --- comments, events, meta ----------------------------------------------------


def test_comments_all_pages_and_foreign_url():
    api, calls = api_for(CmdResult(0, nd(*[comment_obj(i) for i in range(1, 260)]), ""))
    got = run(api.comments(SLUG, 7, since="2026-10-14T00:00:00Z"))
    assert len(got) == 259 and got[0].author == "reporter"
    assert "since=2026-10-14T00%3A00%3A00Z" in calls[0][3]
    api, _ = api_for(
        CmdResult(0, nd(comment_obj(1, url="https://github.com/evil/x/issues/7#c")), "")
    )
    with pytest.raises(ReadError) as e:
        run(api.comments(SLUG, 7))
    assert e.value.kind == "junk"
    api, _ = api_for(CmdResult(0, nd(comment_obj(1, id="1")), ""))
    with pytest.raises(ReadError):
        run(api.comments(SLUG, 7))


def test_events_keep_label_events_and_cap_at_three_pages():
    out = nd(
        event_obj(1),
        event_obj(2, event="closed", label=None),
        event_obj(3, event="unlabeled"),
    )
    api, _ = api_for(CmdResult(0, out, ""))
    got = run(api.label_events(SLUG, 7))
    assert [(e.id, e.event, e.actor, e.label) for e in got] == [
        (1, "labeled", "octo-op", "switchboard"),
        (3, "unlabeled", "octo-op", "switchboard"),
    ]
    api, _ = api_for(CmdResult(0, nd(*[event_obj(i) for i in range(1, 151)]), ""))
    assert len(run(api.label_events(SLUG, 7))) == 150
    api, _ = api_for(CmdResult(0, nd(*[event_obj(i) for i in range(1, 152)]), ""))
    assert run(api.label_events(SLUG, 7)) is None


def test_repo_meta_and_viewer():
    api, _ = api_for(
        CmdResult(
            0,
            json.dumps(
                {"default_branch": "main", "has_issues": True, "can_push": False}
            ),
            "",
        )
    )
    m = run(api.repo_meta(SLUG))
    assert (m.default_branch, m.has_issues, m.can_push) == ("main", True, False)
    api, _ = api_for(
        CmdResult(
            0,
            json.dumps(
                {"default_branch": "main", "has_issues": "yes", "can_push": True}
            ),
            "",
        )
    )
    with pytest.raises(ReadError):
        run(api.repo_meta(SLUG))
    api, _ = api_for(CmdResult(0, json.dumps({"login": "sb-bot"}), ""))
    assert run(api.viewer_login()) == "sb-bot"
    api, _ = api_for(CmdResult(0, json.dumps({"login": 5}), ""))
    with pytest.raises(ReadError):
        run(api.viewer_login())


# --- the one write -------------------------------------------------------------


def test_create_comment_uses_input_never_f():
    seen: dict = {}

    async def runner(argv, env, timeout):
        seen["argv"] = list(argv)
        path = argv[argv.index("--input") + 1]
        seen["payload"] = json.loads(Path(path).read_text())
        seen["path"] = path
        return CmdResult(
            0, json.dumps(comment_obj(55, author="sb-bot", body="hello")), ""
        )

    got = run(a.IssuesApi(AUTH, runner).create_comment(SLUG, 7, "hello"))
    argv = seen["argv"]
    assert argv[1:4] == ["api", "--method", "POST"]
    assert f"repos/{SLUG}/issues/7/comments" in argv
    assert "-f" not in argv and "-F" not in argv and "--field" not in argv
    assert not any(x.startswith("body=") for x in argv)
    assert seen["payload"] == {"body": "hello"}
    assert not Path(seen["path"]).exists()  # the temp file is removed
    assert got.id == 55 and got.author == "sb-bot"


@pytest.mark.parametrize(
    "res",
    [
        CmdResult(124, "", "", timed_out=True),
        CmdResult(0, "<html>", ""),
        CmdResult(0, json.dumps(comment_obj(1, id="x")), ""),
        CmdResult(
            0,
            json.dumps(comment_obj(1, url="https://github.com/evil/x/issues/7#c")),
            "",
        ),
    ],
)
def test_create_comment_lost_or_junk_answer_is_uncertain(res):
    api, _ = api_for(res)
    with pytest.raises(a.Uncertain) as e:
        run(api.create_comment(SLUG, 7, "hello"))
    assert "ghp_" not in str(e.value)


@pytest.mark.parametrize(
    "res",
    [
        CmdResult(1, "", "HTTP 502: Bad Gateway"),
        CmdResult(1, "", f"connection reset {CANARY}"),
        CmdResult(1, "", ""),
    ],
)
def test_create_comment_5xx_or_no_status_is_uncertain(res):
    api, _ = api_for(res)
    with pytest.raises(a.Uncertain) as e:
        run(api.create_comment(SLUG, 7, "hello"))
    assert CANARY not in str(e.value)


@pytest.mark.parametrize(
    "stderr",
    [
        f"HTTP 422: Validation Failed {CANARY}",
        "HTTP 400: Bad Request",
        "HTTP 403: Resource not accessible by integration",
    ],
)
def test_create_comment_4xx_refusal_is_certain(stderr):
    api, _ = api_for(CmdResult(1, "", stderr))
    with pytest.raises(ReadError) as e:
        run(api.create_comment(SLUG, 7, "x"))
    assert e.value.kind == "failed" and CANARY not in str(e.value)


def test_create_comment_certain_failures_stay_typed():
    api, _ = api_for(CmdResult(127, "", "gh: not found"))
    with pytest.raises(ReadError) as e:
        run(api.create_comment(SLUG, 7, "x"))
    assert e.value.kind == "failed"
    api, _ = api_for(CmdResult(1, "", "HTTP 404: Not Found"))
    with pytest.raises(ReadError) as e:
        run(api.create_comment(SLUG, 7, "x"))
    assert e.value.kind == "not_found"
    api, _ = api_for(CmdResult(1, "", "HTTP 403: API rate limit exceeded"))
    with pytest.raises(RateLimited):
        run(api.create_comment(SLUG, 7, "x"))
    api, _ = api_for(CmdResult(1, "", f"HTTP 401: Bad credentials {CANARY}"))
    with pytest.raises(ReadError) as e:
        run(api.create_comment(SLUG, 7, "x"))
    assert e.value.kind == "auth" and CANARY not in str(e.value)


# --- the allowlist ---------------------------------------------------------------


GOOD_JQ = a.COMMENT_JQ


@pytest.mark.parametrize(
    "argv",
    [
        ["api", "--method", "PATCH", f"repos/{SLUG}/issues/7", "--input", "/tmp/x"],
        ["api", "--method", "DELETE", f"repos/{SLUG}/issues/comments/9"],
        [
            "api",
            "--method",
            "POST",
            f"repos/{SLUG}/issues/7/labels",
            "--input",
            "/tmp/x",
        ],
        ["api", "--method", "POST", f"repos/{SLUG}/issues/7/comments", "-f", "body=x"],
        [
            "api",
            "--method",
            "POST",
            f"repos/{SLUG}/issues/7/comments",
            "--input",
            "/tmp/x",
            "--jq",
            ".",
        ],
        [
            "api",
            "--method",
            "POST",
            f"repos/{SLUG}/issues/7/comments",
            "--input",
            "/tmp/x",
            "-f",
            "a=b",
            "--jq",
            GOOD_JQ,
        ],
        ["api", f"repos/{SLUG}/issues/7", "--jq", ". | tojson"],
        ["api", "--paginate", f"repos/{SLUG}/pulls?state=open", "--jq", GOOD_JQ],
        [
            "api",
            "--paginate",
            f"repos/{SLUG}/issues?state=all&per_page=50",
            "--jq",
            GOOD_JQ,
        ],
        ["api", "graphql", "-f", "query=x"],
        ["issue", "close", "7", "--repo", SLUG],
        ["issue", "edit", "7", "--repo", SLUG],
        ["pr", "view", "7", "--repo", SLUG, "--json", "files"],
        ["api", "users/octo op", "--jq", GOOD_JQ],
        ["api", "user", "--jq", ". | tojson"],
    ],
)
def test_argv_outside_the_allowlist_raises_before_running(argv):
    with pytest.raises(ValueError):
        a.check_issues_argv(argv)

    async def runner(*_):
        raise AssertionError("must not run")

    with pytest.raises(ValueError):
        run(a._run(AUTH, argv, runner))


def test_post_input_must_be_the_temp_file_shape():
    base = ["api", "--method", "POST", f"repos/{SLUG}/issues/7/comments"]
    a.check_issues_argv(
        [*base, "--input", "/var/tmp/sb-issue-comment-ab_1.json", "--jq", GOOD_JQ]
    )
    for path in (
        "/etc/passwd",
        "/tmp/x",
        "sb-issue-comment-1.json",
        "/tmp/sb-issue-comment-1.sh",
    ):
        with pytest.raises(ValueError):
            a.check_issues_argv([*base, "--input", path, "--jq", GOOD_JQ])


def test_the_prwatch_allowlist_is_not_loosened():
    from switchboard.prwatch.gh_reads import check_argv

    with pytest.raises(ValueError):
        check_argv(
            [
                "api",
                "--method",
                "POST",
                f"repos/{SLUG}/issues/7/comments",
                "--input",
                "/tmp/x",
                "--jq",
                GOOD_JQ,
            ]
        )
    with pytest.raises(ValueError):
        check_argv(
            [
                "api",
                "--paginate",
                f"repos/{SLUG}/issues?state=open&sort=updated&direction=asc&per_page=50",
                "--jq",
                a.ISSUE_JQ,
            ]
        )


def test_bad_slug_and_number_raise_before_running():
    api, calls = api_for(CmdResult(0, "", ""))
    with pytest.raises(ValueError):
        run(api.issue("not a slug", 7))
    with pytest.raises(ValueError):
        run(api.issue(SLUG, 0))
    assert calls == []


# --- the fake gh through the real reader -----------------------------------------


@pytest.fixture
def fake(tmp_path, monkeypatch):
    src = Path(__file__).parent / "fakes" / "fake_gh.py"
    gh = tmp_path / "gh"
    shutil.copy(src, gh)
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    state = cfg / "fake_state.json"
    st = {
        "login": "sb-bot",
        "issues_write": True,
        "issues": {
            f"{SLUG}#7": {
                "issue": {
                    "number": 7,
                    "node_id": "I_7",
                    "html_url": f"https://github.com/{SLUG}/issues/7",
                    "title": "T",
                    "body": "B",
                    "state": "open",
                    "state_reason": None,
                    "user": {"login": "reporter"},
                    "labels": [{"name": "switchboard"}],
                    "assignees": [{"login": "octo-op"}],
                    "updated_at": "2026-10-14T12:00:00Z",
                },
                "comments": [
                    {
                        "id": 1001,
                        "user": {"login": "reporter"},
                        "author_association": "NONE",
                        "body": "c1",
                        "created_at": "2026-10-14T12:00:00Z",
                    },
                ],
                "events": [
                    {
                        "id": 5001,
                        "event": "labeled",
                        "actor": {"login": "octo-op"},
                        "label": {"name": "switchboard"},
                        "created_at": "2026-10-14T12:00:00Z",
                    },
                ],
            },
            f"{SLUG}#8": {
                "issue": {
                    "number": 8,
                    "node_id": "I_8",
                    "html_url": f"https://github.com/{SLUG}/pull/8",
                    "title": "PR",
                    "body": None,
                    "state": "open",
                    "state_reason": None,
                    "user": {"login": "x"},
                    "labels": [{"name": "switchboard"}],
                    "assignees": [],
                    "updated_at": "2026-10-14T12:30:00Z",
                    "pull_request": {"url": "x"},
                },
                "comments": [],
                "events": [],
            },
        },
    }
    state.write_text(json.dumps(st))

    def api():
        return a.IssuesApi(
            GitHubAuth(str(gh), cfg),
            __import__("switchboard.core.github", fromlist=["run_cmd"]).run_cmd,
        )

    def load():
        return json.loads(state.read_text())

    def put(**kw):
        d = load()
        d.update(kw)
        state.write_text(json.dumps(d))

    return api, load, put


def test_fake_serves_reads_and_one_post(fake):
    api, load, _ = fake
    i = api()
    got = run(i.list_updated(SLUG, label="switchboard", assignee=None, since=None))
    assert [x.number for x in got.issues] == [7]  # the PR is dropped
    assert run(i.list_updated(SLUG, label="nope", assignee=None, since=None))[0] == []
    assert (
        run(
            i.list_updated(
                SLUG,
                label="switchboard",
                assignee="octo-op",
                since="2026-10-14T13:00:00Z",
            )
        ).issues
        == []
    )
    one = run(i.issue(SLUG, 7))
    assert (
        one.title == "T"
        and one.labels == ("switchboard",)
        and one.assignees == ("octo-op",)
    )
    assert [c.body for c in run(i.comments(SLUG, 7))] == ["c1"]
    assert [e.label for e in run(i.label_events(SLUG, 7))] == ["switchboard"]
    assert run(i.repo_meta(SLUG)).default_branch == "main"
    assert run(i.viewer_login()) == "sb-bot"
    assert run(i.user_exists("octo-op")) is True
    posted = run(i.create_comment(SLUG, 7, "from switchboard"))
    assert posted.author == "sb-bot" and posted.body == "from switchboard"
    assert [c.body for c in run(i.comments(SLUG, 7))] == ["c1", "from switchboard"]
    assert load().get("forbidden") in (None, [])


def test_fake_forbids_the_post_unless_issues_write(fake):
    api, load, put = fake
    put(issues_write=False)
    with pytest.raises(ReadError) as e:
        run(api().create_comment(SLUG, 7, "x"))
    assert e.value.kind == "failed"
    assert load()["forbidden"] and len(load()["issues"][f"{SLUG}#7"]["comments"]) == 1


@pytest.mark.parametrize(
    "endpoint,call",
    [
        ("issues_list", "list"),
        ("issue", "issue"),
        ("comments", "comments"),
        ("events", "events"),
        ("repo", "repo"),
    ],
)
@pytest.mark.parametrize(
    "mode,exc,kind",
    [
        ("error", ReadError, "failed"),
        ("timeout", ReadError, "timeout"),
        ("junk", ReadError, "junk"),
        ("rate_limit", RateLimited, None),
        ("auth", ReadError, "auth"),
    ],
)
def test_fake_fault_modes(fake, endpoint, call, mode, exc, kind, monkeypatch):
    api, _, put = fake
    monkeypatch.setattr(a, "TIMEOUT_SECONDS", 1.0)
    put(fail={"endpoint": endpoint, "mode": mode})
    with pytest.raises(exc) as e:
        run(CALLS[call](api()))
    if kind:
        assert e.value.kind == kind


def test_fake_post_faults(fake, monkeypatch):
    api, load, put = fake
    monkeypatch.setattr(a, "TIMEOUT_SECONDS", 1.0)
    put(fail={"endpoint": "post", "mode": "error"})
    with pytest.raises(a.Uncertain):
        run(api().create_comment(SLUG, 7, "x"))
    assert len(load()["issues"][f"{SLUG}#7"]["comments"]) == 1
    put(fail={"endpoint": "post", "mode": "timeout_after_post"})
    with pytest.raises(a.Uncertain):
        run(api().create_comment(SLUG, 7, "kept"))
    assert load()["issues"][f"{SLUG}#7"]["comments"][-1]["body"] == "kept"
    put(fail={"endpoint": "post", "mode": "junk"})
    with pytest.raises(a.Uncertain):
        run(api().create_comment(SLUG, 7, "y"))
    put(fail={"endpoint": "post", "mode": "rate_limit"})
    with pytest.raises(RateLimited):
        run(api().create_comment(SLUG, 7, "y"))


def test_fake_still_forbids_close_edit_and_labels(fake):
    import subprocess

    api, load, _ = fake
    gh = str(Path(api().auth.gh))
    env = {"GH_CONFIG_DIR": str(Path(api().auth.config_dir))}
    for argv in (
        ["issue", "close", "7", "--repo", SLUG],
        ["issue", "edit", "7", "--repo", SLUG],
        [
            "api",
            "--method",
            "POST",
            f"repos/{SLUG}/issues/7/labels",
            "--input",
            "/dev/null",
        ],
        ["api", "--method", "PATCH", f"repos/{SLUG}/issues/7", "--input", "/dev/null"],
    ):
        r = subprocess.run(
            [sys.executable, gh, *argv], env=env, capture_output=True, text=True
        )
        assert r.returncode != 0 and "forbidden" in r.stderr
    assert len(load()["forbidden"]) == 4
