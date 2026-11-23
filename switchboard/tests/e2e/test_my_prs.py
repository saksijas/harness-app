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
