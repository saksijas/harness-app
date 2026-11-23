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
    w.call(w.snap.settled)  # 090 final fix: the refresh the POST kicked has ended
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


# 090 final fix
#
# Ways the fixes could fail, written down before the code:
# 1. a stopped agent's Run (cancelled, or the cap's Stop) still asks the
#    reviewers, or the card's Re-request review cannot override it;
# 2. the settle waits for someone to open the page (after a restart nothing
#    reads the snapshot, so a Run that ends overnight is never settled);
# 3. Run is offered again while the reviewers were asked and have not
#    answered (GitHub keeps the PR in Changes requested), so a second agent
#    redoes addressed feedback; or it stays refused after a new review;
# 4. a bot or App reviewer is asked, and its one login makes the whole call 422.


def test_cancelled_run_is_not_rerequested(w):
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr))
    w.refresh()
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    h.set_pull(w, pr.number, head=NEW_HEAD)  # it pushed, then was stopped
    h.finish(w, t, "cancelled")
    gh_before = len(w.gh_state().get("calls", []))
    h.settle_job(w)
    pulls_read = [
        c for c in w.gh_state().get("calls", [])[gh_before:] if "repos/" in " ".join(c)
    ]
    out = w.get()
    rr = out["rows"][0]["rerequest"]
    stored = w.rows("SELECT error, rerequested_at FROM my_pr_runs")[0]
    assert h.posts(w) == [] and pulls_read == []  # nothing read, nothing posted
    assert (rr["state"], stored["error"], stored["rerequested_at"]) == (
        "skipped", "skipped", None,
    )  # fmt: skip
    h.settle_job(w)  # settled once: a second round asks nothing
    assert h.posts(w) == []
    w.call(w.manager.close_task, t, "cancelled")  # what the finish path does next
    out = w.get()
    assert out["rows"][0]["task_status"] == "cancelled"
    # the card's Re-request review is the operator's override
    r = w.api("POST", f"/api/my-prs/{pr.number}/rerequest")
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "done"
    assert [p["reviewers"] for p in h.posts(w)] == [["ana", "bo"]]
    w.record(
        "cancelled",
        finished_outcome="cancelled",
        posts_after_settle=0,
        gh_pull_reads_after_settle=len(pulls_read),
        state=rr["state"],
        stored_error=stored["error"],
        card_task_status=out["rows"][0]["task_status"],
        manual_rerequest=r.json()["state"],
        posts_after_manual=[p["reviewers"] for p in h.posts(w)],
    )
    h.section(w, "cancelled_not_rerequested")


def test_settle_job_runs_without_a_page_read(w):
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr))
    w.refresh()
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    w.restart()  # the daemon restarts: nothing has read the page since
    h.set_pull(w, pr.number, head=NEW_HEAD)
    h.finish(w, t)
    searches = len(w.search_calls())
    assert w.snap.read is False
    assert "my_prs_settle" in w.app.state.snapshots.jobs
    h.settle_job(w)  # the daemon's job round, no GET
    assert w.snap.read is False and len(w.search_calls()) == searches
    assert [p["reviewers"] for p in h.posts(w)] == [["ana", "bo"]]
    row = w.rows("SELECT rerequested_at, error FROM my_pr_runs")[0]
    assert row["rerequested_at"] is not None and row["error"] is None
    w.record(
        "job",
        jobs=sorted(w.app.state.snapshots.jobs),
        page_read_since_restart=w.snap.read,
        searches_by_the_job=len(w.search_calls()) - searches,
        posts=h.posts(w),
        rerequested=row["rerequested_at"] is not None,
    )
    h.section(w, "settle_job_without_read")


def test_run_refused_while_the_reviewers_were_asked(w):
    before, after = "2026-10-05T08:00:00Z", "2026-10-05T10:00:00Z"  # T0 is 09:00
    pr = h.open_pr(w)
    w.set_search(h.changes_requested(pr, submitted=before))
    w.refresh()
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    h.set_pull(w, pr.number, head=NEW_HEAD)
    h.finish(w, t)
    c = h.refresh_again(w)["rows"][0]
    assert c["rerequest"]["state"] == "done" and c["changes_at"] == before
    # GitHub still says Changes requested: Run is refused, no task opens
    refused = run_post(w, pr.number, 409)
    assert refused["detail"] == (
        "Review was re-requested at 2026-10-05 09:00 UTC; waiting for the reviewers"
    )
    assert len(w.rows("SELECT 1 FROM my_pr_runs")) == 1
    # a reviewer asks for changes again: Run is back
    w.set_search(h.changes_requested(pr, submitted=after))
    c2 = h.refresh_again(w)["rows"][0]
    w.call(w.manager.close_task, t, "done")  # what the finish path does next
    t2 = run_post(w, pr.number)["task_id"]
    assert t2 != t and len(w.rows("SELECT 1 FROM my_pr_runs")) == 2
    w.record(
        "waiting_for_reviewers",
        changes_at=c["changes_at"],
        rerequested_at=c["rerequest"]["at"],
        refused=refused,
        runs_after_refusal=1,
        changes_at_after_new_review=c2["changes_at"],
        second_run_opened=True,
    )
    h.section(w, "run_refused_after_rerequest")


def test_bot_reviewers_are_not_requested(w):
    pr = h.open_pr(w)
    reviews = {"ana": "CHANGES_REQUESTED", "lint-app[bot]": "CHANGES_REQUESTED"}
    w.set_search(h.changes_requested(pr, reviews=reviews))
    c = w.refresh()["rows"][0]
    assert c["changes_by"] == ["ana"]
    t = run_post(w, pr.number)["task_id"]
    w.settle()
    h.set_pull(w, pr.number, head=NEW_HEAD)
    h.finish(w, t)
    h.refresh_again(w)
    assert [p["reviewers"] for p in h.posts(w)] == [["ana"]]
    stored = w.rows("SELECT rerequest_json FROM my_pr_runs")[0]["rerequest_json"]
    w.record(
        "bots",
        reviews=reviews,
        changes_by=c["changes_by"],
        rerequest_json=stored,
        posted=[p["reviewers"] for p in h.posts(w)],
    )
    h.section(w, "bot_reviewers")


# end 090 final fix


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


# 090 Task 5: Ping
def test_ping_sends_dm_as_operator(sw):
    h.ping_world(sw, 7)
    note = "It blocks the release."
    r = h.ping_post(sw, 7, ["U1"], note=note)
    assert r.status_code == 200, r.text
    out = r.json()
    assert [(x["slack_user_id"], x["ok"], x["error"]) for x in out] == [
        ("U1", True, None)
    ]
    opened = [p for m, p in sw.slack.calls if m == "conversations.open"]
    assert opened == [{"users": "U1"}]
    (sent,) = sw.slack.posted
    assert sent["channel"] == "DU1"
    assert sent["text"] == (
        "Can you review this please? <https://github.com/octo/app/pull/7|#7 PR 7>\n"
        + note
    )
    assert sw.slack.tokens == {TOKEN}  # the operator's user token, nothing else
    rows = h.pings(sw)
    assert [(x["number"], x["slack_user_id"], x["ok"]) for x in rows] == [(7, "U1", 1)]
    assert rows[0]["ts"] == out[0]["ts"]
    (ev,) = sw.events(kind="my_prs.pinged")
    blob = str(ev) + r.text + str(sw.rows("SELECT * FROM pr_pings"))
    assert TOKEN not in blob and note not in blob and "review this please" not in blob
    card = sw.get()["rows"][0]
    assert [(p["slack_user_id"], p["name"], p["ok"]) for p in card["pings"]] == [
        ("U1", "Ana", True)
    ]
    sw.record(
        "dm",
        calls=[
            m
            for m, _ in sw.slack.calls
            if m in ("conversations.open", "chat.postMessage")
        ],
        channel=sent["channel"],
        text=sent["text"],
        result=out,
        rows=rows,
        event_data={k: v for k, v in ev.items() if k not in ("at", "subject_id")},
        card_pings=[(p["name"], p["ok"]) for p in card["pings"]],
        token_in_output=TOKEN in blob,
    )
    h.section(sw, "dm", "my_prs_ping")


def test_ping_repeat_guard(sw):
    h.ping_world(sw, 7)
    assert h.ping_post(sw, 7, ["U1"]).status_code == 200
    sent = len(sw.slack.calls)
    r = h.ping_post(sw, 7, ["U2", "U1"])  # U2 is new, U1 is recent: nobody is sent
    assert r.status_code == 409 and r.json()["detail"] == "Pinged Ana 0 min ago"
    assert len(sw.slack.calls) == sent and len(sw.slack.posted) == 1
    sw.clock.advance(timedelta(hours=2, minutes=5))
    r = h.ping_post(sw, 7, ["U1"])
    assert r.json()["detail"] == "Pinged Ana 2 h ago"
    refused = [r.json()["detail"]]
    ok = h.ping_post(sw, 7, ["U2", "U1"], confirm=True)
    assert ok.status_code == 200 and [x["ok"] for x in ok.json()] == [True, True]
    sw.clock.advance(timedelta(hours=4))  # the guard has run out
    assert h.ping_post(sw, 7, ["U1"]).status_code == 200
    sw.record(
        "repeat",
        refused=["Pinged Ana 0 min ago", *refused],
        slack_calls_while_refused=0,
        confirmed=[x["ok"] for x in ok.json()],
        rows=len(h.pings(sw)),
        posted=len(sw.slack.posted),
    )
    h.section(sw, "repeat", "my_prs_ping")


def test_ping_partial_failure(sw):
    h.ping_world(sw, 7)
    sw.slack.missing_users = {"U2"}
    r = h.ping_post(sw, 7, ["U1", "U2"])
    assert r.status_code == 200
    out = r.json()
    assert [(x["slack_user_id"], x["ok"]) for x in out] == [("U1", True), ("U2", False)]
    assert "user_not_found" in out[1]["error"] and out[1]["ts"] is None
    rows = h.pings(sw)
    assert [(x["slack_user_id"], x["ok"]) for x in rows] == [("U1", 1), ("U2", 0)]
    assert len(sw.slack.posted) == 1 and TOKEN not in r.text
    # a failed ping does not start the guard: U2 can be tried again
    sw.slack.missing_users = set()
    assert h.ping_post(sw, 7, ["U2"]).status_code == 200
    card = sw.get()["rows"][0]
    assert {p["slack_user_id"]: p["ok"] for p in card["pings"]} == {
        "U1": True,
        "U2": True,
    }
    sw.record(
        "partial",
        results=[(x["slack_user_id"], x["ok"], x["error"]) for x in out],
        rows=[(x["slack_user_id"], x["ok"], x["error"]) for x in rows],
        posted=len(sw.slack.posted),
        retry_after_failure_allowed=True,
    )
    h.section(sw, "partial", "my_prs_ping")


def test_ping_remembers_pick(sw):
    h.ping_world(sw, 7, requested=["mz3"])
    assert h.people_get(sw)["mapped"] == {}
    r = h.ping_post(sw, 7, ["U123"], remember={"mz3": "U123"})
    assert r.status_code == 200
    saved = sw.rows("SELECT github_login, slack_user_id FROM slack_people")
    assert [(x["github_login"], x["slack_user_id"]) for x in saved] == [("mz3", "U123")]
    sw.record(
        "remember", saved=[(x["github_login"], x["slack_user_id"]) for x in saved]
    )
    h.section(sw, "remember", "my_prs_ping")


def test_ping_off_without_scopes(sw):
    sw.slack.scopes = "users:read,users:read.email"
    h.ping_world(sw, 7)
    r = h.ping_post(sw, 7, ["U1"])
    assert r.status_code == 409 and "im:write" in r.json()["detail"]
    assert r.json()["detail"].startswith("Ping is off: ")
    assert sw.slack.posted == [] and h.pings(sw) == []
    sw.record("off", status=r.status_code, detail=r.json()["detail"])
    h.section(sw, "off", "my_prs_ping")


def test_ping_refusals(sw):
    # the people were never read: Ping is off, and the send does not call Slack
    sw.set_search(
        search_node(7, requested=["ana"]), search_node(8, decision="APPROVED")
    )
    sw.refresh()
    r = h.ping_post(sw, 7, ["U1"])
    assert (r.status_code, r.json()["detail"]) == (
        409,
        "Ping is off: Slack not read yet",
    )
    assert sw.slack.calls == []
    h.people_refresh(sw)
    wrong = h.ping_post(sw, 8, ["U1"])  # approved: not review needed
    assert wrong.status_code == 409 and sw.slack.posted == []
    assert h.ping_post(sw, 99, ["U1"]).status_code == 404
    assert (
        sw.api("POST", "/api/my-prs/7/ping", json={"slack_user_ids": []}).status_code
        == 422
    )
    sw.record(
        "refusals",
        before_people=r.json()["detail"],
        wrong_bucket=wrong.json()["detail"],
        posts_when_refused=len(sw.slack.posted),
    )
    h.section(sw, "refusals", "my_prs_ping")


def test_ping_double_click_is_one_dm(sw):
    from concurrent.futures import ThreadPoolExecutor

    h.ping_world(sw, 7)
    sw.slack.delay = 0.3  # the first send is still awaiting Slack when the second lands
    with ThreadPoolExecutor(2) as pool:
        futs = [pool.submit(h.ping_post, sw, 7, ["U1"]) for _ in range(2)]
        rs = [f.result() for f in futs]
    codes = sorted(r.status_code for r in rs)
    assert codes == [200, 409]
    refused = next(r for r in rs if r.status_code == 409).json()["detail"]
    assert refused.startswith("Pinged Ana ")
    assert len(sw.slack.posted) == 1 and len(h.pings(sw)) == 1
    sw.record(
        "double_click",
        codes=codes,
        refused=refused,
        dms_sent=len(sw.slack.posted),
        rows=len(h.pings(sw)),
    )
    h.section(sw, "double_click", "my_prs_ping")


# end 090 Task 5
