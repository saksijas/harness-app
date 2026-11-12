"""081: the CI watcher's pure tables (prwatch/ci_checks.py).

Failure modes first: a link that only looks like CircleCI (another host,
http), a hold whose description is not a hold's, an ignore list that misses
CircleCI's prefixed names, a verdict that calls nothing "green", a re-run's
older row winning, a log tail that starts mid-character or keeps the head.
"""

from dataclasses import dataclass

import pytest

from switchboard.prwatch import ci_checks as cc

WF = "0d6a1a7e-1111-4222-8333-444455556666"


@dataclass
class C:
    name: str
    bucket: str
    link: str | None = None
    description: str | None = None
    state: str | None = None
    started_at: str | None = None
    completed_at: str | None = None


@pytest.mark.parametrize(
    ("link", "description", "kind"),
    [
        # look-alikes are never CircleCI or Actions
        ("https://circleci.com.evil.example/gh/o/r/1", None, "other"),
        ("http://circleci.com/gh/o/r/12", None, "other"),
        ("https://evil.example/https://circleci.com/gh/o/r/12", None, "other"),
        ("https://github.com.evil/o/r/actions/runs/5", None, "other"),
        (None, None, "other"),
        # a workflow-run link is a hold only when its description says so
        (f"https://circleci.com/workflow-run/{WF}", "CI checks", "job"),
        (f"https://circleci.com/workflow-run/{WF}", "This workflow is on hold", "hold"),
        (f"https://circleci.com/workflow-run/{WF}", "Approved by jo", "hold"),
        (f"https://app.circleci.com/workflow/{WF}?utm=x", None, "rollup"),
        ("https://circleci.com/gh/o/r/12", None, "job"),
        ("https://github.com/o/r/actions/runs/5/job/9", None, "action"),
    ],
)
def test_kind_of(link, description, kind):
    assert cc.kind_of(link, description) == kind


def test_links():
    assert cc.job_of("https://circleci.com/gh/o/r/12?x") == ("gh/o/r", 12)
    assert cc.gh_run_of("https://github.com/o/r/actions/runs/5/job/9") == 5
    assert cc.workflow_id_of(f"https://circleci.com/workflow-run/{WF.upper()}") == WF
    assert cc.workflow_id_of("https://circleci.com/gh/o/r/1") is None


@pytest.mark.parametrize(
    ("name", "base"),
    [
        (
            "ci/circleci: Preview Deployment (Platform)/Approve Reset DB",
            "Approve Reset DB",
        ),
        ("CI/CircleCI:   build", "build"),
        ("unit", "unit"),
        ("a/b/c", "c"),
    ],
)
def test_base_name(name, base):
    assert cc.base_name(name) == base


def test_rows_ignore_hold_and_reruns():
    rows = cc.rows_of(
        [
            C(
                "ci/circleci: Preview Deployment (Platform)",
                "pending",
                f"https://app.circleci.com/workflow/{WF}",
            ),
            C(
                "ci/circleci: P/Approve Preview",
                "pending",
                f"https://circleci.com/workflow-run/{WF}",
                "on hold",
            ),
            C(
                "ci/circleci: P/Approve Reset DB",
                "pending",
                f"https://circleci.com/workflow-run/{WF}",
                "on hold",
            ),
            C("test", "fail", started_at="2026-11-12T10:00:00Z"),
            C("test", "pass", started_at="2026-11-12T10:05:00Z"),
        ],
        ignore=["Preview Deployment (Platform)"],
        holds=["Approve Preview"],
    )
    by = {r.name: r for r in rows}
    assert by["ci/circleci: Preview Deployment (Platform)"].ignored
    assert by["ci/circleci: P/Approve Preview"].hold
    assert not by["ci/circleci: P/Approve Reset DB"].hold  # not listed
    assert [r.bucket for r in rows if r.name == "test"] == ["pass"]  # newest run


@pytest.mark.parametrize(
    ("buckets", "verdict"),
    [
        ([], "none"),
        (["skipping"], "none"),  # nothing passed is never green
        (["pass", "pending"], "pending"),
        (["pass", "cancel"], "red"),
        (["pending", "fail"], "red"),
        (["pass", "skipping"], "green"),
    ],
)
def test_verdict(buckets, verdict):
    rows = cc.rows_of([C(f"c{i}", b) for i, b in enumerate(buckets)])
    assert cc.verdict(rows) == verdict


def test_verdict_and_failing_skip_ignored():
    rows = cc.rows_of(
        [
            C("a", "pass"),
            C("b", "fail"),
            C("roll", "fail", f"https://app.circleci.com/workflow/{WF}"),
        ],
        ignore=["b"],
    )
    assert cc.verdict(rows) == "red"
    assert [r.name for r in cc.failing(rows)] == ["roll"]  # only the rollup left
    rows = cc.rows_of(
        [C("job", "fail"), C("roll", "fail", f"https://app.circleci.com/workflow/{WF}")]
    )
    assert [r.name for r in cc.failing(rows)] == ["job"]


def test_log_slug_is_safe_and_distinct():
    a, b = cc.log_slug("build/test"), cc.log_slug("build-test")
    assert a != b and a.startswith("build-test-") and b.startswith("build-test-")
    for name in ("../../x", "ci/circleci: ", "éé", "a" * 500):
        slug = cc.log_slug(name)
        assert "/" not in slug and ".." not in slug and len(slug) <= 67


def test_tail_bytes_keeps_the_end_on_a_line_and_a_character():
    text = "head\n" + "é" * 3000 + "\nlast line\n"
    kept, dropped = cc.tail_bytes(text, 100)
    assert kept.endswith("last line\n") and "head" not in kept
    assert len(kept.encode()) <= 100 and dropped == len(text.encode()) - len(
        kept.encode()
    )
    assert cc.tail_bytes("short", 100) == ("short", 0)


# fix round 1: 017's verdict when the ignore list covers the required checks,
# or every check (ci_watch.without_ignored; ruling 2's edge cases)
def _read(kind, required, all_):
    from switchboard.prwatch.gh_reads import Check, ChecksRead

    def mk(rows):
        return tuple(Check(n, b, "") for n, b in rows)

    return ChecksRead(kind, mk(required), mk(all_))


def test_all_required_ignored_judges_the_remaining_checks_only():
    from switchboard.prwatch import gh_reads
    from switchboard.prwatch.ci_watch import without_ignored

    read = _read(
        "pending",
        [("ci/circleci: preview", "pending")],
        [("ci/circleci: preview", "pending"), ("lint", "pass"), ("unit", "fail")],
    )
    got, only = without_ignored(read, ["preview"])
    assert not only and got.required == ()
    assert [c.name for c in got.all] == ["lint", "unit"]  # never the ignored one
    assert gh_reads.classify_checks(got) == "failed"
    read = _read(
        "pending",
        [("ci/circleci: preview", "pending")],
        [("ci/circleci: preview", "pending"), ("lint", "pass")],
    )
    got, only = without_ignored(read, ["preview"])
    assert gh_reads.classify_checks(got) == "passed" and not only


def test_every_check_ignored_is_flagged_not_none():
    from switchboard.prwatch.ci_watch import without_ignored

    read = _read("pending", [], [("ci/circleci: preview", "pending")])
    got, only = without_ignored(read, ["preview"])
    assert only and got.all == () and got.kind == "none"
    # nothing read at all is not "only ignored": 017's no-CI rules apply
    got, only = without_ignored(_read("none", [], []), ["preview"])
    assert not only
    rows = cc.rows_of([C("ci/circleci: preview", "pending")], ignore=["preview"])
    assert cc.verdict(rows) == "green"
