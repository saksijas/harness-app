"""055 Task 6, the E2E world (spec 2026-11-03-055 Tests): a review
conversation on GitHub between a composed task's builder and reviewer, on
the real daemon (ComposeWorld), the fake gh (`review_writes`) and the fake
runtimes. Never real GitHub.

Failure modes, written before the code (AGENTS.md):
1. the findings are not posted inline, or the verdict line is missing or
   at another SHA than the one reviewed;
2. a second verdict at the same SHA posts a second review;
3. the builder is not woken with the open findings, or its answers are not
   read from their threads;
4. the recheck goes to a fresh reviewer, or starts before the fixes are
   pushed, or twice for one head;
5. an accepted thread is not resolved, a follow-up lands outside its
   thread, or crew would see a delta the reviewer never accepted;
6. the operator's comment is not a finding (or the finish goes through
   while it is open);
7. past the round cap the builder is woken again, or more than one
   operator question is raised;
8. with the flag off anything is posted or stored.
"""

import json
import re

import pytest

from switchboard.compose import records
from tests.e2e import m4_harness
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "review_conversation"
SLUG = m4_harness.SLUG
# crew v1.2, src/crew/work.py: what `crew merge` reads in review bodies
FINDING = re.compile(r"(?im)^\s*finding\s+#(\d+)\b")
DELTA = re.compile(r"(?i)\bdelta\s+#(\d+)\s+at\s+[0-9a-f]{7,40}\b")
TWO = [
    {
        "severity": "Important",
        "path": "app/login.py",
        "line": 2,
        "text": "login() never checks the password",
    },
    {
        "severity": "Minor",
        "path": "app/login.py",
        "line": 1,
        "text": "name the function for what it does",
    },
]


def world(tmp_path, monkeypatch, *, on=True, rounds=3) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    if on:
        w.edit_settings(review={"github_conversation": True, "github_rounds": rounds})
    w.start()
    w.set_gh(review_writes=True)
    return w


@pytest.fixture
def w(tmp_path, monkeypatch):
    world_ = world(tmp_path, monkeypatch)
    yield world_
    world_.stop()


class Pr:
    def __init__(self, w: ComposeWorld, t: str, builder: str, reviewer: str, n: int):
        self.w, self.t, self.b, self.r, self.n = w, t, builder, reviewer, n

    @property
    def key(self) -> str:
        return f"{SLUG}#{self.n}"

    def row(self) -> dict:
        return self.w.gh_state()["pr_reads"][self.key]

    def reviews(self) -> list[dict]:
        return self.row()["reviews"]

    def roots(self) -> list[dict]:
        return [c for c in self.row()["review_comments"] if c["in_reply_to"] is None]

    def threads(self) -> list[dict]:
        return self.w.gh_state().get("review_threads", {}).get(self.key, [])

    def head(self) -> str:
        branch = self.w.call(records.get, self.w.core, self.t).branch
        sha = self.w.remote_sha(branch)
        assert sha
        return sha

    def add(self, kind: str, body: str, **extra) -> int:
        """Someone on GitHub writes `body` (the builder's gh, the operator)."""
        state = self.w.gh_state()
        gid = int(state.get("next_gh_id") or 9001)
        state["next_gh_id"] = gid + 1
        item = {
            "gh_id": gid,
            "author": "sb-bot",
            "association": "OWNER",
            "body": body,
            "created_at": "2026-11-03T22:00:00Z",
            **extra,
        }
        if kind == "review_comment":
            item = {
                "path": None,
                "line": None,
                "commit_id": None,
                "in_reply_to": None,
                **item,
            }
        name = {"review_comment": "review_comments", "issue_comment": "issue_comments"}
        state["pr_reads"][self.key][name[kind]].append(item)
        self.w.set_gh(**{k: v for k, v in state.items() if k != "calls"})
        return gid

    def push(self) -> None:
        got = self.w.brain_user_wake(
            f"push {self.t}",
            calls=[("push_branch", {"task": self.t, "agent_id": self.b})],
        )
        assert not got["is_error"], got
        self.w.settle()

    def verdict(self, kind: str, **args) -> str:
        return self.w.agents.tool(self.r, "verdict", {"kind": kind, "text": "", **args})

    def rounds(self) -> list[dict]:
        return self.w.rows(
            "SELECT round, verdict, state, reviewed_sha FROM gh_review_rounds"
            " ORDER BY round"
        )

    def findings(self) -> list[dict]:
        return self.w.rows(
            "SELECT n, source, state, answer_kind FROM gh_review_findings ORDER BY n"
        )


def opened(w: ComposeWorld) -> Pr:
    """A composed task with a builder whose work is pushed as PR #n, and a
    review agent at the PR's head."""
    t = w.open_composed("Add login", "Add login, tested")
    b = w.spawn(t, "build", "claude")
    w.agents.commit(
        b, {"app/login.py": "def login(user, password):\n    return True\n"}
    )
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
        "number": pr["number"],
        "url": pr["url"],
        "state": "OPEN",
        "headRefOid": w.remote_sha(branch),
        "live_head": branch,
        "baseRefName": "main",
        "headRefName": branch,
        "author": {"login": "sb-bot"},
        "isDraft": False,
        "isCrossRepository": False,
        "mergedAt": None,
        "issue_comments": [],
        "review_comments": [],
        "reviews": [],
        "checks": "none",
    }
    w.set_gh(**{k: v for k, v in state.items() if k != "calls"})
    head = w.remote_sha(branch)
    r = w.spawn(t, "review", "claude", checkout_ref=head)
    return Pr(w, t, b, r, pr["number"])


def last_line(body: str) -> str:
    return [x for x in body.splitlines() if x.startswith("verdict:")][-1]


def test_conversation_world(w):
    p = opened(w)
    head1 = p.head()

    # 1 two findings, posted inline as one COMMENT review at the reviewed head
    said = p.verdict("changes", text="Two problems.", findings=TWO)
    assert "Core posted it on PR" in said, said
    (rev,) = p.reviews()
    assert rev["review_state"] == "COMMENTED" and rev["commit_id"] == head1
    assert last_line(rev["body"]) == f"verdict: changes at {head1}"
    assert sorted(int(m) for m in FINDING.findall(rev["body"])) == [1, 2]
    roots = p.roots()
    assert [(c["path"], c["line"]) for c in roots] == [
        ("app/login.py", 2),
        ("app/login.py", 1),
    ]
    note = p.w.sent_texts(p.b)[-1]
    assert "finding #1" in note and "finding #2" in note and "/replies" in note
    w.record(
        "1 two findings posted inline",
        verdict=last_line(rev["body"]),
        inline=[f"{c['path']}:{c['line']}" for c in roots],
    )

    # 2 the same verdict again at the same SHA posts nothing
    again = p.verdict("changes", text="Two problems.", findings=TWO)
    assert "Already posted" in again, again
    assert len(p.reviews()) == 1
    w.record("2 re-posting at the same SHA posts nothing", reviews=len(p.reviews()))

    # 3 the builder fixes both and answers in each thread; the recheck waits
    # for the push, then goes to the same reviewer with only the deltas
    fix = w.agents.commit(
        p.b, {"app/login.py": "def check(user, pw):\n    return pw\n"}
    )
    p.add(
        "review_comment",
        f"delta #1 at {fix[:7]}: checks it now",
        in_reply_to=roots[0]["gh_id"],
    )
    p.add(
        "review_comment",
        f"delta #2 at {fix[:7]}: renamed to check",
        in_reply_to=roots[1]["gh_id"],
    )
    w.agents.idle(p.b, "fixed both, answered on GitHub")
    assert "the recheck waits for the push" in w.notebook(p.t)
    assert not any("Recheck" in x for x in p.w.sent_texts(p.r))
    p.push()
    head2 = p.head()
    assert head2 != head1
    rechecks = [x for x in p.w.sent_texts(p.r) if "Recheck" in x]
    assert len(rechecks) == 1 and f"git diff {head1}..{head2}" in rechecks[0]
    assert [f["state"] for f in p.findings()] == ["answered", "answered"]
    w.agents.idle(p.b, "nothing new")  # a second pass: no second recheck
    assert len([x for x in p.w.sent_texts(p.r) if "Recheck" in x]) == 1
    w.record(
        "3 two deltas, one recheck to the same reviewer",
        reviewer_is_same=p.rounds()[0]["state"] == "recheck",
    )

    # 4 the reviewer accepts #1 and follows up on #2
    said = p.verdict(
        "changes",
        text="One left.",
        accept=[1],
        followups=[{"n": 2, "text": "the test for it is missing"}],
    )
    assert "round 2" in said, said
    assert [t["isResolved"] for t in p.threads()] == [True, False]
    follow = [
        c
        for c in p.row()["review_comments"]
        if c["in_reply_to"] == roots[1]["gh_id"] and "switchboard:core" in c["body"]
    ]
    assert len(follow) == 1 and "the test for it is missing" in follow[0]["body"]
    rev2 = p.reviews()[-1]
    assert rev2["commit_id"] == head2
    assert last_line(rev2["body"]) == f"verdict: changes at {head2}"
    assert [int(m) for m in DELTA.findall(rev2["body"])] == [1]
    assert [int(m) for m in FINDING.findall(rev2["body"])] == [2]
    assert "finding #2" in p.w.sent_texts(p.b)[-1]
    w.record(
        "4 one thread resolved, one follow-up",
        threads=[t["isResolved"] for t in p.threads()],
        verdict=last_line(rev2["body"]),
    )

    # 5 a second delta, then approve at the new head
    fix2 = w.agents.commit(
        p.b, {"tests/test_login.py": "def test_check():\n    pass\n"}
    )
    p.add(
        "review_comment",
        f"delta #2 at {fix2[:7]}: added the test",
        in_reply_to=roots[1]["gh_id"],
    )
    p.push()
    head3 = p.head()
    assert any(f"{head2}..{head3}" in x for x in p.w.sent_texts(p.r))
    said = p.verdict("approve", text="Both fixed.")
    rev3 = p.reviews()[-1]
    assert last_line(rev3["body"]) == f"verdict: approve at {head3}"
    assert sorted(int(m) for m in DELTA.findall(rev3["body"])) == [2]
    assert all(t["isResolved"] for t in p.threads())
    assert [f["state"] for f in p.findings()] == ["accepted", "accepted"]
    w.record(
        "5 approve at the new head",
        verdict=last_line(rev3["body"]),
        rounds=[[r["round"], r["verdict"], r["state"]] for r in p.rounds()],
    )

    # 6 the operator's own comment is a finding; the finish waits for it
    p.add("issue_comment", "Please also log failed logins.")
    w.agents.idle(p.b, "idle")
    rows = p.findings()
    assert rows[-1] == {
        "n": 3,
        "source": "operator",
        "state": "open",
        "answer_kind": None,
    }
    assert "finding #3" in p.w.sent_texts(p.b)[-1]
    done = w.brain_user_wake(
        f"finish {p.t}",
        calls=[
            ("finish", {"task": p.t, "outcome": "pr", "pr_url": p.w.prs()[-1]["url"]})
        ],
    )
    assert "review finding(s) are open" in done["result"], done
    w.record(
        "6 the operator's comment is finding #3; finish waits", finish=done["result"]
    )
    write_world_artifact(w, ARTIFACT, "conversation")


def test_round_cap_asks_the_operator_once(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, rounds=1)
    try:
        p = opened(w)
        p.verdict("changes", text="One.", findings=TWO[:1])
        root = p.roots()[0]["gh_id"]
        fix = w.agents.commit(p.b, {"app/login.py": "def login(u, p):\n    return p\n"})
        p.add("review_comment", f"delta #1 at {fix[:7]}: done", in_reply_to=root)
        p.push()
        sent = len(p.w.sent_texts(p.b))
        said = p.verdict("changes", followups=[{"n": 1, "text": "still wrong"}])
        assert "round 2" in said, said
        assert [r["state"] for r in p.rounds()] == ["done", "capped"]
        q = w.pending_question(p.t)
        assert (
            "Review rounds on PR" in q.body["question"] and "#1" in q.body["question"]
        )
        assert q.body["options"] == [
            "Fix it on GitHub myself",
            "Merge with the open threads",
            "Stop the task",
        ]
        assert len(p.w.sent_texts(p.b)) == sent  # the builder is not woken again
        asks = w.rows(
            "SELECT COUNT(*) AS n FROM workflow_questions WHERE workflow_id = ?",
            w.call(records.get, w.core, p.t).workflow_id,
        )
        assert asks[0]["n"] == 1
        w.record(
            "7 the round cap gives one operator question",
            question=q.body["question"],
            options=q.body["options"],
        )
        write_world_artifact(w, ARTIFACT, "cap")
    finally:
        w.stop()


def test_flag_off_changes_nothing(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, on=False)
    try:
        p = opened(w)
        said = p.verdict("changes", text="Two problems.", findings=TWO)
        assert said == "reported to the orchestrator", said
        assert p.reviews() == [] and "review_calls" not in w.gh_state()
        assert w.rows("SELECT * FROM gh_review_rounds") == []
        assert w.rows("SELECT * FROM gh_review_findings") == []
        assert not any("finding #1" in x for x in p.w.sent_texts(p.b))
        w.record("8 flag off: nothing posted or stored", said=said)
        write_world_artifact(w, ARTIFACT, "off")
    finally:
        w.stop()


def test_artifact_is_json():
    data = json.loads((m4_harness.ARTIFACTS / f"{ARTIFACT}.e2e.json").read_text())
    assert set(data["worlds"]) == {"conversation", "cap", "off"}
