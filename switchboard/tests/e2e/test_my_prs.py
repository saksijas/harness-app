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
