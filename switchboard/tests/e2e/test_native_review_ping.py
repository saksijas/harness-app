"""091 Task 8: one Slack ping per reviewer (spec 2026-11-25-091 §9.1).
One artifact, `native_review_ping`.

Failure modes, written before the code:
1. a reviewer is pinged twice for one PR (a second record, a later PR's
   ping, the PR going ready after it was pinged as non-draft);
2. a draft PR pings before it is ready, or a PR that turns ready pings
   nobody (the watch pass never reaches the hook);
3. no Slack token or missing scopes ends in a question, a retry, or a ping
   that fails per send instead of a recorded skip;
4. `native.ping_reviewers: false` still sends;
5. a login with no Slack match blocks the other reviewers' pings;
6. a Slack failure fails the PR recording;
7. a composed repo's PR (not native) pings anyone;
8. the repeat guard borrows the My PRs page's 4 hours, so a ping after 5
   hours repeats.
"""

import pytest

from switchboard.prwatch import poller
from tests.e2e.my_prs_harness import FakeSlack, member
from tests.e2e.native_harness import NativeWorld

TOKEN = "xoxp-native-token"
PEOPLE = [
    member("U1", "ana", "ana@example.com"),
    member("U2", "bo", "bo@example.com"),
]
SCOPES = "im:write,users:read,users:read.email,chat:write"


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SLACK_USER_TOKEN", TOKEN)
    w = NativeWorld(tmp_path, monkeypatch)
    w.slack = FakeSlack([PEOPLE], SCOPES)
    w.native_repo()
    w.manager.slack_transport = w.slack
    w.set_gh(my_prs_emails={"ana": "ana@example.com", "bo": "bo@example.com"})
    yield w
    w.stop()


def plan_pr(w, task, head, *, draft=False, expect=2):
    w.session_commits(task, {"docs/superpowers/plans/p.md": head}, branch=head)
    assert w.bash(task, f"git push -u origin {head}").allowed
    before = len(w.task_events(task, "native.pinged")) + len(
        w.task_events(task, "native.ping_skipped")
    )
    got = w.session_opens_pr(task, head=head, draft=draft)
    w.wait(
        lambda: (
            len(w.task_events(task, "native.pinged"))
            + len(w.task_events(task, "native.ping_skipped"))
            >= before + expect
        ),
        f"{expect} ping outcomes",
    )
    return got


def dms(w):
    return [(p["channel"], p["text"]) for p in w.slack.posted]


def pinged(w, task):
    return [e["login"] for e in w.task_events(task, "native.pinged")]


def skipped(w, task):
    return [
        (e["login"], e["reason"]) for e in w.task_events(task, "native.ping_skipped")
    ]


def pings(w):
    return w.rows("SELECT repo, number, slack_user_id, ok FROM pr_pings ORDER BY rowid")


def test_a_recorded_pr_pings_each_reviewer_once(world):
    w = world
    task = w.admit("x", reviewers=("ana", "bo"))
    pr = plan_pr(w, task, "x-plan")
    assert sorted(pinged(w, task)) == ["ana", "bo"]
    assert sorted(c for c, _ in dms(w)) == ["DU1", "DU2"]
    assert all(
        f"#{pr['number']}" in t and "Can you review this" in t for _, t in dms(w)
    )
    # the note is the PR's own title (the fake gh titles a PR with its head)
    assert all(t.endswith("\n" + "x-plan") for _, t in dms(w))
    assert w.core.get_task(task).title != "x-plan"
    assert w.native_prs(task)[0].title == "x-plan"
    # the same PR recorded again, and 5 hours later an implementation PR
    assert w.record_again(task, pr["url"]) is None
    w.advance(minutes=300)
    w.session_commits(task, {"src/fee.py": "x = 1\n"}, branch="x-build")
    assert w.bash(task, "git push -u origin x-build").allowed
    before = len(w.task_events(task, "native.pinged"))
    pr2 = w.session_opens_pr(task, head="x-build")
    w.wait(lambda: len(w.task_events(task, "native.pinged")) >= before + 2, "pings")
    first = [p for p in pings(w) if p["number"] == pr["number"]]
    assert len(first) == 2 and all(p["ok"] for p in first)
    assert len(w.slack.posted) == 4  # two for each PR, none repeated
    assert [p["number"] for p in pings(w)].count(pr2["number"]) == 2
    w.record(
        "pings",
        task=task,
        dms=sorted(dms(w)),
        pinged=sorted(pinged(w, task)),
        pr_pings=[(p["number"], p["slack_user_id"], p["ok"]) for p in pings(w)],
    )
    w.write_artifact("native_review_ping")


def ready(w, number):
    """GitHub: the PR is no longer a draft."""
    state = w.gh_state()
    for p in state["prs"]:
        if p["number"] == number:
            p["isDraft"] = False
    for row in (state.get("pr_reads") or {}).values():
        if row["number"] == number:
            row["isDraft"] = False
    w.set_gh(**state)


def test_a_draft_pings_nobody_until_it_is_ready(world):
    w = world
    task = w.admit("x", reviewers=("ana", "bo"))
    pr = plan_pr(w, task, "x-plan", draft=True, expect=0)
    assert w.slack.posted == [] and w.native_pr_rows(task)[0]["draft"] == 1
    poll = lambda: w.call(  # noqa: E731
        poller.poll_one, w.core, w.watch_for(pr)["id"], now=w.clock(), force=True
    )
    poll()  # still a draft
    assert w.slack.posted == []
    ready(w, pr["number"])
    poll()
    assert sorted(pinged(w, task)) == ["ana", "bo"]
    assert w.native_pr_rows(task)[0]["draft"] == 0
    poll()  # a later pass pings nobody again
    assert len(w.slack.posted) == 2


def test_no_token_skips_each_reviewer_without_a_question(world, monkeypatch):
    w = world
    monkeypatch.delenv("SLACK_USER_TOKEN")
    task = w.admit("x", reviewers=("ana", "bo"))
    plan_pr(w, task, "x-plan")
    assert sorted(skipped(w, task)) == [
        ("ana", "no_slack_token"),
        ("bo", "no_slack_token"),
    ]
    assert w.slack.posted == [] and pinged(w, task) == []
    assert w.rows("SELECT id FROM questions") == []
    assert len(w.native_pr_rows(task)) == 1  # the recording stands


def test_missing_scopes_skip(world):
    w = world
    w.slack.scopes = "users:read"
    task = w.admit("x", reviewers=("ana",))
    plan_pr(w, task, "x-plan", expect=1)
    assert skipped(w, task) == [("ana", "missing_scopes")]
    assert w.slack.posted == []


def test_off_pings_nothing(world):
    w = world
    w.set_native(ping_reviewers=False)
    w.manager.slack_transport = w.slack
    task = w.admit("x", reviewers=("ana", "bo"))
    plan_pr(w, task, "x-plan", expect=0)
    w.settle()
    assert w.slack.posted == []
    assert pinged(w, task) == [] and skipped(w, task) == []


def test_a_login_with_no_match_is_skipped_and_the_other_pinged(world):
    w = world
    task = w.admit("x", reviewers=("zed", "bo"))
    plan_pr(w, task, "x-plan")
    assert skipped(w, task) == [("zed", "no_slack_match")]
    assert pinged(w, task) == ["bo"]
    assert [c for c, _ in dms(w)] == ["DU2"]


def test_a_slack_failure_is_a_skip_and_the_recording_stands(world):
    w = world
    w.slack.missing_users.add("U1")
    task = w.admit("x", reviewers=("ana", "bo"))
    plan_pr(w, task, "x-plan")
    assert pinged(w, task) == ["bo"]
    assert [who for who, _ in skipped(w, task)] == ["ana"]
    assert len(w.native_pr_rows(task)) == 1


def test_a_composed_repo_pings_nobody(tmp_path, monkeypatch):
    from switchboard.prwatch import store as prwatch_store

    monkeypatch.setenv("SLACK_USER_TOKEN", TOKEN)
    w = NativeWorld(tmp_path, monkeypatch)
    try:
        w.slack = FakeSlack([PEOPLE], SCOPES)
        w.up()  # the repo stays composed
        w.manager.slack_transport = w.slack
        pr = w.someone_opens_pr("theirs", {"src/a.py": "x = 1\n"})

        def watch() -> None:
            with w.core.tx():
                prwatch_store.start_watch_tx(
                    w.core.conn, slug="octo/app", number=pr["number"],
                    url=pr["url"], task_id=None, origin="delivery",
                    now=w.core.clock(), settings=w.manager.config.settings.pr_watch,
                )  # fmt: skip

        w.call(watch)
        wid = w.watch_for(pr)["id"]
        w.call(poller.poll_one, w.core, wid, now=w.clock(), force=True)
        w.settle()
        assert w.slack.posted == [] and w.slack.calls == []
        assert pings(w) == []
        assert w.rows("SELECT kind FROM events WHERE kind LIKE 'native.ping%'") == []
    finally:
        w.stop()


# --- fix round 2 --------------------------------------------------------------


class GatedSlack(FakeSlack):
    """The fake Slack whose DMs wait until `release()`."""

    def __init__(self, *a):
        super().__init__(*a)
        self.open = True

    async def call_with_headers(self, method, token, payload):
        import asyncio

        while method == "chat.postMessage" and not self.open:
            await asyncio.sleep(0.01)
        return await super().call_with_headers(method, token, payload)


def test_a_rate_limited_title_read_keeps_the_pr(world, monkeypatch):
    from datetime import UTC, datetime

    from switchboard.prwatch import gh_reads

    async def limited(*a, **k):
        raise gh_reads.RateLimited(datetime(2026, 1, 1, tzinfo=UTC))

    monkeypatch.setattr(gh_reads, "pr_title", limited)
    w = world
    task = w.admit("x", reviewers=("ana",))
    plan_pr(w, task, "x-plan", expect=1)
    assert w.task_events(task, "native.pr_record_failed") == []
    assert [r["number"] for r in w.native_pr_rows(task)] == [1]
    assert pinged(w, task) == ["ana"]
    # the title is unknown: the note falls back to the task's title
    assert w.slack.posted[0]["text"].endswith("\n" + w.core.get_task(task).title)


def test_a_pr_title_is_not_live_slack_markup(world, monkeypatch):
    from switchboard.prwatch import gh_reads

    async def evil(*a, **k):
        return "<!channel> see <http://x.test|here> & more"

    monkeypatch.setattr(gh_reads, "pr_title", evil)
    w = world
    task = w.admit("x", reviewers=("ana",))
    plan_pr(w, task, "x-plan", expect=1)
    text = w.slack.posted[0]["text"]
    note = text.split("\n", 1)[1]
    assert note == "&lt;!channel&gt; see &lt;http://x.test|here&gt; &amp; more"
    assert "<!channel>" not in text


def test_park_does_not_wait_on_slack(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setenv("SLACK_USER_TOKEN", TOKEN)
    w = NativeWorld(tmp_path, monkeypatch)
    try:
        w.slack = GatedSlack([PEOPLE], SCOPES)
        w.slack.open = False
        w.native_repo()
        w.manager.slack_transport = w.slack
        w.set_gh(my_prs_emails={"ana": "ana@example.com", "bo": "bo@example.com"})
        task = w.admit("x", reviewers=("ana", "bo"))
        w.session_commits(task, {"docs/superpowers/plans/p.md": "p"}, branch="x-plan")
        assert w.bash(task, "git push -u origin x-plan").allowed
        # the PR is opened outside the session's recorded tool call: the
        # recorder missed it, `park` records it
        got = subprocess.run(
            ["gh", "pr", "create", "--repo", "octo/app", "--head", "x-plan",
             "--base", "main", "--title", "x-plan"],
            env=w._session_env(w.spec(task)), cwd=w._worktree(task),
            capture_output=True, text=True, timeout=60,
        )  # fmt: skip
        assert got.returncode == 0, got.stderr
        w._github_follows()
        url = got.stdout.strip().splitlines()[-1]
        assert w.native_pr_rows(task) == []
        parked = w.tool(task, "park", {"reason": "plan out", "waiting_on": [url]})
        assert parked.startswith("Parked")
        # park returned: parked and recorded, while the DMs are held back
        assert len(w.task_events(task, "native.parked")) == 1
        assert len(w.task_events(task, "native.pr_recorded")) == 1
        assert w.slack.posted == [] and pinged(w, task) == []
        w.record(
            "park returned",
            parked=len(w.task_events(task, "native.parked")),
            recorded=len(w.task_events(task, "native.pr_recorded")),
            dms=len(w.slack.posted), pinged=len(pinged(w, task)),
        )  # fmt: skip
        w.slack.open = True
        w.wait(lambda: len(pinged(w, task)) == 2, "both pinged once released")
        w.record(
            "slack released", dms=len(w.slack.posted), pinged=sorted(pinged(w, task))
        )
        w.write_artifact("native_review_ping_park")
    finally:
        w.stop()
