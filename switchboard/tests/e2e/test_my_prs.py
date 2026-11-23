"""090 Task 1: the My PRs snapshot and its read API (`GET /api/my-prs`,
`POST /api/my-prs/refresh`).

Ways it could fail, written down before the code:
1. a PR in the wrong bucket (a draft with a decision, a review requested
   with no decision, an approved PR that is a draft);
2. the kind from the wrong paths (a spec under docs/ read as docs only, docs
   plus code read as docs);
3. a read that calls gh (the page polls: the snapshot is filled by the
   refresher only);
4. the page on with no repo set, or an unknown alias read as a repo;
5. a failed refresh that empties the list or turns the read into a 500;
6. CI, merge state and stacking misread (a stack child shown as mergeable
   with no parent, conflicts hidden by the stack chip);
7. the search not the operator's: another author, a closed PR or a second
   repo in the query.

Each test is one section of its own artifact.
"""

import pytest

from switchboard.compose import records
from switchboard.my_prs.run import REQUEST_TEXT
from tests.e2e import my_prs_harness as h
from tests.e2e.my_prs_harness import MyPrsWorld, search_node


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = MyPrsWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def test_buckets_and_kinds(w):
    w.set_search(
        search_node(1, draft=True, decision="APPROVED"),
        search_node(2, decision="APPROVED", ci="SUCCESS"),
        search_node(3, requested=["ana"], ci="PENDING"),
        search_node(4, decision="CHANGES_REQUESTED", ci="FAILURE", merge="DIRTY",
                    reviews={"ana": "CHANGES_REQUESTED", "bo": "APPROVED"}),
        search_node(5, decision="REVIEW_REQUIRED", requested=["bo", "cy"],
                    merge="BEHIND"),
        search_node(6),
        search_node(7, paths=["docs/guide/intro.md", "docs/guide/faq.md"]),
        search_node(8, paths=["docs/superpowers/specs/x-design.md", "docs/a.md"]),
        search_node(9, paths=["docs/a.md", "app/b.py"], merge="UNKNOWN",
                    mergeable="CONFLICTING"),
        search_node(10, head="feature/10", base="feature/11", merge="CLEAN"),
        search_node(11, head="feature/11", paths=["docs/superpowers/plans/p.md"]),
        search_node(12, base="feature/gone"),
    )  # fmt: skip
    out = w.refresh()
    rows = {r["number"]: r for r in out["rows"]}
    assert [r["bucket"] for r in out["rows"]] == sorted(
        (r["bucket"] for r in out["rows"]),
        key=[
            "changes_requested",
            "review_needed",
            "approved",
            "no_review",
            "draft",
        ].index,
    )
    assert out["tally"] == {
        "changes_requested": 1,
        "review_needed": 2,
        "approved": 1,
        "no_review": 7,
        "draft": 1,
    }
    assert rows[1]["bucket"] == "draft" and rows[1]["review"] == "approved"
    assert rows[4]["changes_by"] == ["ana"]
    assert rows[5]["requested"] == ["bo", "cy"]
    assert [rows[n]["kind"] for n in (6, 7, 8, 9, 11)] == [
        "code", "docs", "spec", "code", "spec",
    ]  # fmt: skip
    assert [rows[n]["ci"] for n in (2, 3, 4, 6)] == [
        "green", "running", "failing", "not_run",
    ]  # fmt: skip
    assert [rows[n]["merge"] for n in (4, 5, 9, 10, 12, 6)] == [
        "conflicts", "behind", "conflicts", "stacked:#11", "mergeable", "mergeable",
    ]  # fmt: skip
    assert all(
        (r["task_id"], r["task_status"], r["rerequest"], r["pings"])
        == (None, None, None, [])
        for r in out["rows"]
    )
    calls = w.search_calls()
    assert [c["q"] for c in calls] == ["is:pr is:open author:@me repo:octo/app"]
    assert calls[0]["paged"] is True
    w.record(
        "refresh",
        order=[(r["number"], r["bucket"]) for r in out["rows"]],
        tally=out["tally"],
        kinds={n: r["kind"] for n, r in sorted(rows.items())},
        ci={n: r["ci"] for n, r in sorted(rows.items())},
        merge={n: r["merge"] for n, r in sorted(rows.items())},
        repo=out["repo"],
        query=calls[0]["q"],
    )
    w.write_artifact("my_prs_buckets")


def test_read_never_calls_gh(w):
    w.set_search(search_node(1, decision="APPROVED"))
    first = w.get()
    assert first["rows"] == [] and first["refreshing"] is True  # never filled
    w.refresh()
    before = len(w.search_calls())
    pages = [w.get() for _ in range(20)]
    assert len(w.search_calls()) == before
    assert all(p["as_of"] is not None and len(p["rows"]) == 1 for p in pages)
    w.record(
        "reads",
        gh_calls_for_20_reads=len(w.search_calls()) - before,
        total_gh_calls=len(w.search_calls()),
        as_of_set=True,
        first_read_refreshing=first["refreshing"],
    )
    w.write_artifact("my_prs_reads")


def test_failed_refresh_keeps_the_list_and_says_why(w):
    w.set_search(search_node(1))
    w.refresh()
    w.set_gh(my_prs_fail="HTTP 502: Bad Gateway")
    assert w.call(w.snap.refresh) is False
    out = w.get()
    assert [r["number"] for r in out["rows"]] == [1]
    assert out["refresh_error"] is not None
    assert "Bad Gateway" not in out["refresh_error"]  # gh's text is not echoed
    r = w.api("POST", "/api/my-prs/refresh")
    assert r.status_code == 202
    w.set_gh(my_prs_fail="")
    assert w.call(w.snap.refresh) is True
    assert w.get()["refresh_error"] is None
    w.record("failure", kept=[1], error_shown=True, recovered=True)
    w.write_artifact("my_prs_failure")


def test_page_off_without_repo(tmp_path, monkeypatch):
    world = MyPrsWorld(tmp_path, monkeypatch, repo=None)
    world.start()
    try:
        r = world.api("GET", "/api/my-prs")
        assert (r.status_code, r.json()["detail"]) == (
            404, "My PRs is off: set my_prs.repo",
        )  # fmt: skip
        r2 = world.api("POST", "/api/my-prs/refresh")
        assert r2.status_code == 404
        assert world.search_calls() == []
        world.record("off", get=r.status_code, refresh=r2.status_code,
                     detail=r.json()["detail"], gh_calls=0)  # fmt: skip
        world.write_artifact("my_prs_off")
    finally:
        world.stop()


# 090 Task 3: Run and the re-request
#
# Ways Run and the re-request could fail, written down before the code:
# 1. a second Run (a double click, a stale page) opens a second task;
# 2. Run on a PR that is not waiting on changes opens a task;
# 3. the request text or the PR path is not what the brief fixed (the task
#    does not read the PR, or the operator's words are lost);
# 4. the reviewers are asked again though the agent pushed nothing;
# 5. the reviewers are asked again on a closed or merged PR;
# 6. the wrong people are asked (not exactly those whose latest review asked
#    for changes when Run was clicked);
# 7. a failed re-request is lost, or stops the others, or has no retry;
# 8. a settle failure fails the page read;
# 9. a finished task is asked twice (a second refresh re-requests).

NEW_HEAD = "b" * 40


def run_post(w, number, status=201):
    r = w.api("POST", f"/api/my-prs/{number}/run")
    assert r.status_code == status, f"{r.status_code}: {r.text}"
    return r.json()


def card(w, number):
    return next(r for r in w.get()["rows"] if r["number"] == number)


def task_goal(w, task_id):
    return w.call(records.get, w.core, task_id).goal


def test_run_opens_one_task(w):
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr))
    w.refresh()
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    goal = task_goal(w, t)
    assert REQUEST_TEXT in goal and f"Continue PR #{pr.number}" in goal
    again = run_post(w, pr.number, 409)
    assert again["task_id"] == t
    title = w.rows("SELECT title FROM tasks WHERE id = ?", t)[0]["title"]
    assert title == f"PR #{pr.number}: Login by a person"
    run = w.rows("SELECT * FROM my_pr_runs")
    assert [(r["task_id"], r["number"], r["repo"]) for r in run] == [
        (t, pr.number, "app")
    ]
    assert run[0]["head_sha_at_start"] == pr.sha
    assert run[0]["rerequest_json"] == '["ana", "bo"]'
    c = card(w, pr.number)
    assert (c["task_id"], c["rerequest"]["state"]) == (t, "running")
    assert len(w.rows("SELECT 1 FROM composed_tasks")) == 1
    w.record(
        "run",
        tasks_after_two_clicks=1,
        second_click=again,
        title=title,
        rerequest_json=run[0]["rerequest_json"],
        head_at_start_is_pr_head=run[0]["head_sha_at_start"] == pr.sha,
        card_state=c["rerequest"]["state"],
        card_task_status=c["task_status"],
        goal_has_request=REQUEST_TEXT in goal,
    )
    h.section(w, "run_opens_one_task")


def test_run_refused_outside_changes_requested(w):
    w.set_search(search_node(7, requested=["ana"]), search_node(8, decision="APPROVED"))
    w.refresh()
    bodies = [run_post(w, n, 409) for n in (7, 8)]
    r = w.api("POST", "/api/my-prs/99/run")
    assert r.status_code == 404
    assert w.rows("SELECT 1 FROM my_pr_runs") == []
    assert w.rows("SELECT 1 FROM composed_tasks") == []
    w.record("refused", bodies=bodies, unknown_pr=r.status_code, tasks=0)
    h.section(w, "run_refused")


def test_settle_rerequests_after_push(w):
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr))
    w.refresh()
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    h.set_pull(w, pr.number, head=NEW_HEAD)
    out = h.refresh_again(w)  # the task is still open: nothing is asked
    assert h.posts(w) == [] and out["rows"][0]["rerequest"]["state"] == "running"
    h.finish(w, t)
    out = h.refresh_again(w)
    assert h.posts(w) == [
        {
            "path": f"repos/octo/app/pulls/{pr.number}/requested_reviewers",
            "reviewers": ["ana", "bo"],
        }
    ]
    rr = out["rows"][0]["rerequest"]
    assert (rr["state"], rr["logins"], rr["error"]) == ("done", ["ana", "bo"], None)
    assert rr["at"] is not None
    ev = [e for e in w.events(kind="my_prs.rerequested") if e["subject_id"] == t]
    assert len(ev) == 1
    h.refresh_again(w)
    assert len(h.posts(w)) == 1  # asked once
    w.record(
        "rerequested",
        posts=h.posts(w),
        state=rr["state"],
        at_set=rr["at"] is not None,
        events=len(ev),
        posts_after_a_second_refresh=len(h.posts(w)),
    )
    h.section(w, "settle_rerequests")


def test_settle_no_push(w):
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr))
    w.refresh()
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    h.set_pull(w, pr.number, head=pr.sha)  # unchanged
    h.finish(w, t)
    out = h.refresh_again(w)
    rr = out["rows"][0]["rerequest"]
    assert h.posts(w) == [] and rr["state"] == "no_push" and rr["at"] is None
    row = w.rows("SELECT error, rerequested_at FROM my_pr_runs")[0]
    assert (row["error"], row["rerequested_at"]) == ("no_push", None)
    w.record("no_push", posts=len(h.posts(w)), state=rr["state"], stored=row["error"])
    h.section(w, "settle_no_push")


def test_settle_pr_closed_skips(w):
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr))
    w.refresh()
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    h.set_pull(w, pr.number, state="closed", head=NEW_HEAD)  # pushed, then closed
    h.finish(w, t)
    out = h.refresh_again(w)
    rr = out["rows"][0]["rerequest"]
    assert h.posts(w) == [] and rr["state"] == "skipped"
    w.record("skipped", posts=len(h.posts(w)), state=rr["state"])
    h.section(w, "settle_pr_closed")


def test_rerequest_failure_and_retry(w):
    a, b = h.open_pr(w, "feature/a"), h.open_pr(w, "feature/b")
    w.set_search(
        h.changes_requested(a),
        h.changes_requested(b, reviews={"cy": "CHANGES_REQUESTED"}),
    )
    w.refresh()
    ta, tb = (run_post(w, p.number)["task_id"] for p in (a, b))
    w.settle()
    for p in (a, b):
        h.set_pull(w, p.number, head=NEW_HEAD)
    w.set_gh(
        my_prs_post_fail="gh: Validation Failed (HTTP 422)",
        my_prs_post_fail_pr=a.number,
    )  # only a's call fails
    for t in (ta, tb):
        h.finish(w, t)
    h.refresh_again(w)
    states = {r["number"]: r["rerequest"] for r in w.get()["rows"]}
    assert states[a.number]["state"] == "failed"
    assert states[b.number]["state"] == "done"  # a's failure did not stop b
    assert (
        "422" in states[a.number]["error"]
        and "Validation" not in states[a.number]["error"]
    )
    stored = w.rows("SELECT task_id, error FROM my_pr_runs ORDER BY number")
    assert [bool(r["error"]) for r in stored] == [True, False]
    h.refresh_again(w)
    assert len(h.posts(w)) == 2  # a failed run is not retried by the refresh
    w.set_gh(my_prs_post_fail="")
    r = w.api("POST", f"/api/my-prs/{a.number}/rerequest")
    assert r.status_code == 200, r.text
    assert (r.json()["state"], r.json()["error"]) == ("done", None)
    again = w.api("POST", f"/api/my-prs/{a.number}/rerequest")
    assert again.status_code == 409
    w.record(
        "failure_and_retry",
        states_after_422={
            "a": states[a.number]["state"],
            "b": states[b.number]["state"],
        },
        error_shown=states[a.number]["error"],
        posts_before_fix=2,
        retry_a=r.json()["state"],
        b_in_same_settle=states[b.number]["state"],
        third_click=again.status_code,
        reviewers=[p["reviewers"] for p in h.posts(w)],
    )
    h.section(w, "failure_and_retry")


def test_rerequest_refused_while_the_task_runs_and_settle_failure_keeps_the_read(w):
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr))
    w.refresh()
    run_post(w, pr.number)
    w.settle()
    r = w.api("POST", f"/api/my-prs/{pr.number}/rerequest")
    assert r.status_code == 409
    r404 = w.api("POST", "/api/my-prs/99/rerequest")
    assert r404.status_code == 404
    # a settle that blows up is logged; the read still answers
    import switchboard.my_prs.run as my_run

    async def boom(*a, **k):
        raise RuntimeError("settle exploded")

    orig = my_run.settle
    my_run.settle = boom
    try:
        out = h.refresh_again(w)
    finally:
        my_run.settle = orig
    assert [x["number"] for x in out["rows"]] == [pr.number]
    w.record("guards", running=r.status_code, unknown=r404.status_code, read_ok=True)
    h.section(w, "guards")


# 090 Task 4: the Slack people and the GitHub-to-Slack map
#
# Ways it could fail, written down before the code:
# 1. a second page of users.list dropped (the cursor not followed);
# 2. bots, Slackbot or deleted users offered as people to ping;
# 3. a saved pick lost to an email match, or an email matched loosely (case,
#    a wrong person) so a ping goes to a stranger;
# 4. the people read calling Slack or gh (the page polls: the snapshot only);
# 5. the scopes unchecked, so Ping looks usable and then fails per send;
# 6. no token read as "all scopes", or the token leaked in a response;
# 7. a gh email lookup repeated on every refresh, or a failed one remembered.

from datetime import timedelta  # noqa: E402

from switchboard.my_prs import people as my_people  # noqa: E402
from tests.e2e.my_prs_harness import FakeSlack, member  # noqa: E402

TOKEN = "xoxp-secret-token-value"
PAGE1 = [
    member("U1", "ana", "Ana@Example.com", real="Ana Horvat"),
    member("UB", "buildbot", "bot@example.com", bot=True),
    member("U2", "bo", "bo@example.com"),
    member("UD", "gone", "gone@example.com", deleted=True),
    member("USLACKBOT", "slackbot"),
]
PAGE2 = [member("U3", "dee", "dee@example.com"), member("U4", "dan", "dan@example.com")]


@pytest.fixture
def sw(tmp_path, monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", TOKEN)
    world = MyPrsWorld(tmp_path, monkeypatch)
    world.slack = FakeSlack([PAGE1, PAGE2], "im:write,users:read,users:read.email")
    world.start()
    world.manager.slack_transport = world.slack
    yield world
    world.stop()


def test_directory_reads_all_pages(sw):
    out = h.people_refresh(sw)
    ids = [p["id"] for p in out["people"]]
    assert ids == ["U1", "U2", "U3", "U4"]  # no bot, no Slackbot, no deleted
    ana = out["people"][0]
    assert (ana["first_name"], ana["display"], ana["email"]) == (
        "Ana", "ana", "Ana@Example.com",
    )  # fmt: skip
    cursors = [p.get("cursor") for m, p in sw.slack.calls if m == "users.list"]
    assert cursors == [None, "c1"]
    assert TOKEN not in sw.api("GET", "/api/my-prs/people").text
    assert sw.slack.tokens == {TOKEN}
    w = sw
    w.record(
        "directory",
        ids=ids,
        users_list_cursors=cursors,
        first_name=ana["first_name"],
        scopes=out["scopes"],
        as_of_set=out["as_of"] is not None,
    )
    h.section(w, "directory_pages", "my_prs_people")


def test_match_saved_then_email(sw):
    sw.set_search(search_node(1, requested=["ana", "bo", "cy", "dee"]))
    sw.set_gh(
        my_prs_emails={"ana": "ana@example.com", "dee": "dee@example.com", "cy": ""},
    )
    sw.refresh()
    sw.call(lambda: my_people.remember(sw.core, "bo", "U2"))
    sw.call(lambda: my_people.remember(sw.core, "dee", "U4"))  # not dee's own email
    out = h.people_refresh(sw)
    # ana by email (the case differs), bo by the saved pick, dee by the saved
    # pick over her email, cy unknown
    assert out["mapped"] == {"ana": "U1", "bo": "U2", "dee": "U4"}
    first_calls = h.email_calls(sw)
    assert sorted(first_calls) == ["ana", "bo", "cy", "dee"]
    # under an hour, nothing new: no Slack call, no gh call
    sw.clock.advance(timedelta(minutes=59))
    before = len(sw.slack.calls)
    again = h.people_again(sw)
    assert (len(sw.slack.calls), h.email_calls(sw)) == (before, first_calls)
    calls_59 = len(sw.slack.calls) - before
    assert again["mapped"] == out["mapped"]
    # an hour on, the directory is read again, the emails are not
    sw.clock.advance(timedelta(minutes=2))
    h.people_again(sw)
    assert sw.slack.count("users.list") == 4  # two pages, twice
    assert h.email_calls(sw) == first_calls
    # a re-pick replaces the saved one
    sw.call(lambda: my_people.remember(sw.core, "bo", "U3"))
    assert h.people_get(sw)["mapped"]["bo"] == "U3"
    saved = sw.rows("SELECT github_login, slack_user_id FROM slack_people ORDER BY 1")
    sw.record(
        "match",
        mapped=out["mapped"],
        email_lookups=sorted(first_calls),
        slack_calls_after_59_min=calls_59,
        users_list_calls_after_an_hour=sw.slack.count("users.list") - 2,
        saved=[(r["github_login"], r["slack_user_id"]) for r in saved],
        repicked_bo=h.people_get(sw)["mapped"]["bo"],
    )
    h.section(sw, "match", "my_prs_people")


def test_unknown_login_and_failed_email_lookup(sw):
    sw.set_search(search_node(1, requested=["zed", "ana"]))
    sw.set_gh(my_prs_emails={"ana": "ana@example.com"}, my_prs_email_fail=["zed"])
    sw.refresh()
    out = h.people_refresh(sw)
    assert out["mapped"] == {"ana": "U1"}  # zed: no mapping, no failure
    sw.set_gh(my_prs_emails={"ana": "ana@example.com", "zed": "dan@example.com"},
              my_prs_email_fail=[])  # fmt: skip
    slack_before = len(sw.slack.calls)
    out = h.people_again(sw)  # a failed lookup was not remembered: asked again
    assert len(sw.slack.calls) == slack_before  # only gh was asked
    assert out["mapped"] == {"ana": "U1", "zed": "U4"}
    assert h.email_calls(sw).count("ana") == 1
    assert h.email_calls(sw).count("zed") == 2
    sw.record(
        "unknown",
        first=["ana"],
        after_zed_is_found=out["mapped"],
        lookups=h.email_calls(sw),
    )
    h.section(sw, "unknown_and_failed", "my_prs_people")


def test_read_never_calls_slack_or_gh(sw):
    sw.set_search(search_node(1, requested=["ana"]))
    sw.set_gh(my_prs_emails={"ana": "ana@example.com"})
    sw.refresh()
    h.people_refresh(sw)
    slack, gh = len(sw.slack.calls), len(h.email_calls(sw)) + len(sw.search_calls())
    reads = [h.people_get(sw) for _ in range(20)]
    assert len(sw.slack.calls) == slack
    assert len(h.email_calls(sw)) + len(sw.search_calls()) == gh
    assert all(r["as_of"] is not None for r in reads)
    sw.record(
        "reads",
        slack_calls_for_20_reads=len(sw.slack.calls) - slack,
        gh_calls_for_20_reads=len(h.email_calls(sw)) + len(sw.search_calls()) - gh,
    )
    h.section(sw, "reads", "my_prs_people")


def test_scopes_missing_disables(sw):
    sw.slack.scopes = "users:read,users:read.email,chat:write"
    out = h.people_refresh(sw)
    assert out["scopes"] == {"ok": False, "missing": ["im:write"]}
    assert len(out["people"]) == 4  # the directory still reads
    sw.slack.scopes = "im:write,users:read,users:read.email"
    out = h.people_again(sw)
    assert out["scopes"] == {"ok": True, "missing": []}
    sw.record("scopes", without_im_write={"ok": False, "missing": ["im:write"]},
              fixed=out["scopes"])  # fmt: skip
    h.section(sw, "scopes", "my_prs_people")


def test_slack_blip_keeps_the_people(sw):
    good = h.people_refresh(sw)
    assert good["scopes"]["ok"] and len(good["people"]) == 4
    sw.slack.fail_auth = True
    sw.clock.advance(timedelta(minutes=61))  # the hourly read is due
    out = h.people_again(sw)
    assert out["people"] == good["people"] and out["scopes"] == good["scopes"]
    assert out["refresh_error"] is not None
    sw.slack.fail_auth = False
    out = h.people_again(sw)
    assert out["refresh_error"] is None and out["scopes"]["ok"]
    sw.record(
        "blip",
        kept_people=len(good["people"]),
        kept_scopes=good["scopes"],
        error_shown=True,
        recovered=True,
    )
    h.section(sw, "slack_blip", "my_prs_people")


def test_no_token(tmp_path, monkeypatch):
    monkeypatch.delenv("SLACK_USER_TOKEN", raising=False)
    w = MyPrsWorld(tmp_path, monkeypatch)
    w.slack = FakeSlack([PAGE1, PAGE2], "im:write,users:read,users:read.email")
    w.start()
    w.manager.slack_transport = w.slack
    try:
        out = h.people_refresh(w)
        assert out["scopes"] == {
            "ok": False,
            "missing": ["im:write", "users:read", "users:read.email"],
        }
        assert out["people"] == [] and out["mapped"] == {}
        assert w.slack.calls == []  # nothing was sent without a token
        w.record("no_token", scopes=out["scopes"], people=0, slack_calls=0)
        h.section(w, "no_token", "my_prs_people")
    finally:
        w.stop()


def test_people_off_without_repo(tmp_path, monkeypatch):
    world = MyPrsWorld(tmp_path, monkeypatch, repo=None)
    world.start()
    try:
        r = world.api("GET", "/api/my-prs/people")
        assert r.status_code == 404
    finally:
        world.stop()


# end 090 Task 4
