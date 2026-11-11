"""073, the E2E world (spec 2026-11-10-073-human-qa-design): a composed
task's Human QA stop between review and merge, on the real daemon
(ComposeWorld), the fake gh (`review_writes`) and the fake runtimes. Never
real GitHub.

Failure modes, written before the code (AGENTS.md):
1. with `qa` set, `finish(pr)` closes the task (no stop), or posts no ask,
   or the ask lacks the @mention, the PR link, the preview link or the reply
   format;
2. a second `finish(pr)` while the ask is open posts a second ask or closes
   the task;
3. a comment by someone who is not a tester, a comment older than the ask,
   or Core's own comment settles the ask;
4. a fail does not reach the live builder with the notes, or wakes nobody;
5. a `finish(pr)` after a fail at the same head asks again or closes;
6. after the builder's push an old answer counts for the new head;
7. a pass does not let `finish(pr)` close the task with "Human QA passed"
   in the ready notice, or a second watch is made;
8. the card does not show "QA <name>" while the ask is open, or keeps it
   after the answer;
9. a cancel leaves the ask open;
10. with no `qa` the finish changes in any way (no ask, no row).
"""

import json

import pytest

from switchboard.compose import records
from tests.e2e import m4_harness
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "human_qa"
SLUG = m4_harness.SLUG
QA = {
    "testers": [{"name": "Ana", "github": "ana-qa"}],
    "preview_url": "https://pr-{number}.preview.example.com",
}


def world(tmp_path, monkeypatch, *, qa=True) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    if qa:
        w.edit_repo(qa=QA)
    w.start()
    w.set_gh(review_writes=True)
    return w


@pytest.fixture
def w(tmp_path, monkeypatch):
    world_ = world(tmp_path, monkeypatch)
    yield world_
    world_.stop()


class Pr:
    def __init__(self, w: ComposeWorld, t: str, builder: str, n: int, url: str):
        self.w, self.t, self.b, self.n, self.url = w, t, builder, n, url

    @property
    def key(self) -> str:
        return f"{SLUG}#{self.n}"

    def comments(self) -> list[dict]:
        return self.w.gh_state()["pr_reads"][self.key]["issue_comments"]

    def asks(self) -> list[dict]:
        return [c for c in self.comments() if "switchboard:qa" in c["body"]]

    def head(self) -> str:
        branch = self.w.call(records.get, self.w.core, self.t).branch
        sha = self.w.remote_sha(branch)
        assert sha
        return sha

    def comment(self, author: str, body: str) -> int:
        """Someone writes an issue comment on the PR."""
        state = self.w.gh_state()
        gid = int(state.get("next_gh_id") or 9001)
        state["next_gh_id"] = gid + 1
        state["pr_reads"][self.key]["issue_comments"].append(
            {"gh_id": gid, "author": author, "association": "NONE", "body": body,
             "created_at": "2026-11-10T12:00:00Z"}
        )  # fmt: skip
        self.w.set_gh(**{k: v for k, v in state.items() if k != "calls"})
        return gid

    def finish(self) -> dict:
        return self.w.brain_user_wake(
            f"finish {self.t}",
            calls=[("finish", {"task": self.t, "outcome": "pr", "pr_url": self.url})],
        )

    def push(self, files: dict[str, str]) -> None:
        self.w.agents.commit(self.b, files)
        got = self.w.brain_user_wake(
            f"push {self.t}",
            calls=[("push_branch", {"task": self.t, "agent_id": self.b})],
        )
        assert not got["is_error"], got
        self.w.settle()

    def poll(self) -> None:
        self.w.tick(seconds=301)  # pr_watch.poll_seconds
        self.w.settle()

    def rows(self) -> list[dict]:
        return self.w.rows(
            "SELECT state, answered_by, notes FROM compose_qa WHERE task_id = ?"
            " ORDER BY asked_at, rowid",
            self.t,
        )

    def waits(self) -> str | None:
        """The card's 068 `why` while it waits for QA ("QA Ana"), else None."""
        why = self.w.api("GET", f"/api/tasks/{self.t}/card").json()["why"]
        if why is None or not str(why["who"] or "").startswith("QA "):
            return None
        assert why["kind"] == "waits" and why["label"] == f"⏳ Waits: {why['who']}"
        return why["who"]


def opened(w: ComposeWorld) -> Pr:
    """A composed task with a builder whose work is pushed as PR #n."""
    t = w.open_composed("Add login", "Add login, tested")
    b = w.spawn(t, "build", "claude")
    w.agents.commit(b, {"app/login.py": "def login(user, password):\n    return 1\n"})
    got = w.brain_user_wake(
        f"publish {t}",
        calls=[
            ("push_branch", {"task": t, "agent_id": b}),
            ("open_pr", {"task": t, "title": "Login", "body": "b"}),
        ],
    )
    assert not got["is_error"], got
    pr = w.prs()[-1]
    branch = w.call(records.get, w.core, t).branch
    state = w.gh_state()
    state.setdefault("pr_reads", {})[f"{SLUG}#{pr['number']}"] = {
        "number": pr["number"], "url": pr["url"], "state": "OPEN",
        "headRefOid": w.remote_sha(branch), "live_head": branch,
        "baseRefName": "main", "headRefName": branch,
        "author": {"login": "sb-bot"}, "isDraft": False,
        "isCrossRepository": False, "mergedAt": None,
        "issue_comments": [], "review_comments": [], "reviews": [],
        "checks": "none",
    }  # fmt: skip
    w.set_gh(**{k: v for k, v in state.items() if k != "calls"})
    return Pr(w, t, b, pr["number"], pr["url"])


def test_human_qa_world(w):
    p = opened(w)
    head1 = p.head()

    # 1 finish asks the tester on the PR; the task stays open
    got = p.finish()
    assert not got["is_error"], got
    assert "waiting for Human QA by Ana" in got["result"], got
    (ask,) = p.asks()
    body = ask["body"]
    assert "@ana-qa" in body and p.url in body, body
    assert f"https://pr-{p.n}.preview.example.com" in body, body
    assert "/qa pass" in body and "/qa fail" in body and head1[:7] in body, body
    assert w.task(p.t)["status"] == "active"
    assert p.rows() == [{"state": "asked", "answered_by": None, "notes": None}]
    assert p.waits() == "QA Ana"
    watches = w.rows("SELECT task_id, number FROM pr_watches")
    assert watches == [{"task_id": p.t, "number": p.n}]
    w.record("1 finish asks Ana on the PR", result=got["result"], waits=p.waits())

    # 2 finish again while the ask is open: refused, no second ask
    again = p.finish()
    assert again["is_error"] and "is open on PR" in again["result"], again
    assert len(p.asks()) == 1 and w.task(p.t)["status"] == "active"
    w.record("2 a second finish waits", result=again["result"])

    # 3 a non-tester's "/qa pass" and Core's own comment count for nothing
    p.comment("mallory", "/qa pass looks fine to me")
    p.poll()
    assert p.rows()[0]["state"] == "asked" and p.waits() == "QA Ana"
    w.record("3 a non-tester's pass is ignored", state=p.rows()[0]["state"])

    # 4 Ana fails it: the builder gets the notes, the orchestrator a wake
    wakes = len(w.brain_wakes())
    p.comment("Ana-QA", "/qa fail: the login button does nothing on Safari")
    p.poll()
    w.settle_wakes()
    assert p.rows() == [
        {
            "state": "failed",
            "answered_by": "Ana",
            "notes": "the login button does nothing on Safari",
        }
    ]
    note = w.sent_texts(p.b)[-1]
    assert "Human QA failed" in note and "does nothing on Safari" in note, note
    assert any(p.t in x["task_ids"] for x in w.brain_wakes()[wakes:])
    assert p.waits() is None
    assert "Human QA failed by Ana" in w.notebook(p.t)
    w.record("4 Ana fails it; the builder has the notes", note=note)

    # 5 finish at the same head after the fail: refused, nothing asked
    same = p.finish()
    assert same["is_error"] and "Human QA failed" in same["result"], same
    assert len(p.asks()) == 1 and w.task(p.t)["status"] == "active"
    w.record("5 the same head is not asked again", result=same["result"])

    # 6 the builder's fix is pushed: a new ask; the old answer does not count
    p.push({"app/login.py": "def login(user, password):\n    return 2\n"})
    head2 = p.head()
    assert head2 != head1
    got = p.finish()
    assert not got["is_error"] and "waiting for Human QA" in got["result"], got
    assert len(p.asks()) == 2 and head2[:7] in p.asks()[-1]["body"]
    p.poll()
    assert [r["state"] for r in p.rows()] == ["failed", "asked"]
    assert p.waits() == "QA Ana"
    w.record("6 a new ask at the fixed head", states=[r["state"] for r in p.rows()])

    # 7 Ana passes it: finish closes the task, ready for the operator's merge
    p.comment("ana-qa", "/qa pass")
    p.poll()
    w.settle_wakes()
    assert [r["state"] for r in p.rows()] == ["failed", "passed"]
    assert p.waits() is None
    done = p.finish()
    assert done["result"] == "finished: PR verified", done
    assert w.task(p.t)["status"] == "done"
    ready = w.rows(
        "SELECT text FROM messages WHERE direction = 'core_to_user'"
        " AND text LIKE 'PR ready for review%'"
    )
    assert len(ready) == 1 and "Human QA passed by Ana." in ready[0]["text"], ready
    assert len(w.rows("SELECT id FROM pr_watches")) == 1
    w.record("7 a pass lets finish close it", ready=ready[0]["text"])
    write_world_artifact(w, ARTIFACT, "world")


def test_cancel_withdraws_the_open_ask(w):
    p = opened(w)
    got = p.finish()
    assert "waiting for Human QA" in got["result"], got
    out = w.brain_user_wake(
        f"cancel {p.t}", calls=[("finish", {"task": p.t, "outcome": "cancelled"})]
    )
    assert not out["is_error"], out
    assert [r["state"] for r in p.rows()] == ["withdrawn"]
    # a late pass after the cancel settles nothing
    p.comment("ana-qa", "/qa pass")
    p.poll()
    assert [r["state"] for r in p.rows()] == ["withdrawn"]


def test_an_open_ask_left_without_its_watch_gets_it_back(w):
    """A stop between the ask's commit and its watch: the next finish (still
    refused) starts the watch, so the answer is read."""
    p = opened(w)
    assert "waiting for Human QA" in p.finish()["result"]

    def drop() -> None:
        with w.core.tx():
            w.core.conn.execute("DELETE FROM pr_watch_notices")
            w.core.conn.execute("DELETE FROM pr_watches")

    w.call(drop)
    again = p.finish()
    assert again["is_error"] and "is open on PR" in again["result"], again
    assert len(w.rows("SELECT id FROM pr_watches")) == 1 and len(p.asks()) == 1
    p.comment("ana-qa", "/qa pass")
    p.poll()
    assert [r["state"] for r in p.rows()] == ["passed"]


def test_a_qa_answer_is_no_review_finding(tmp_path, monkeypatch):
    """With 055's conversation on, the tester's `/qa fail` is QA's, never an
    operator finding that would hold the finish."""
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_repo(qa=QA)
    w.edit_settings(review={"github_conversation": True})
    w.start()
    w.set_gh(review_writes=True)
    try:
        p = opened(w)
        r = w.spawn(p.t, "review", "claude", checkout_ref=p.head())
        said = w.agents.tool(r, "verdict", {"kind": "approve", "text": "fine"})
        assert "Core posted it on PR" in said, said
        assert "waiting for Human QA" in p.finish()["result"]
        p.comment("ana-qa", "/qa fail: the form loses its input")
        p.poll()
        assert [r["state"] for r in p.rows()] == ["failed"]
        found = w.rows("SELECT n FROM gh_review_findings WHERE source = 'operator'")
        assert found == []
    finally:
        w.stop()


def test_no_qa_finishes_as_before(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, qa=False)
    try:
        p = opened(w)
        done = p.finish()
        assert done["result"] == "finished: PR verified", done
        assert p.asks() == [] and p.rows() == []
        assert w.task(p.t)["status"] == "done"
    finally:
        w.stop()


def test_artifact_is_json():
    data = json.loads((m4_harness.ARTIFACTS / f"{ARTIFACT}.e2e.json").read_text())
    assert set(data["worlds"]) == {"world"}
