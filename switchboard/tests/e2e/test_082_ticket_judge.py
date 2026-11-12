"""082 end to end (spec 2026-11-12-082 D1-D7): the ticket judge, on the real
daemon (ComposeLinearWorld: FakeLinear, the dashboard API, the orchestrator's
tools), with a fake judge model at the model boundary.

Ways it can fail, written before the code (spec D5):
1. off: any Linear call or model call is made, or a ticket appears;
2. reuse: a confident, available match is not linked (no `linear_issues`
   link, no `tasks.linear_id`), the operator's goal is replaced by the
   ticket's, or a previewed choice is judged a second time;
3. create: a low confidence, junk, a key that is not a candidate, or an
   unavailable candidate (someone else's, already started, already a
   Switchboard task) is reused instead of a new ticket being created; a
   created ticket is assigned or labelled (the poller would admit it);
4. zero candidates: the model is called anyway;
5. Linear down: the task is refused instead of starting without a ticket;
6. a lost create answer sends the create twice, or leaves no link when the
   issue is there;
7. a secret in the pasted text reaches Linear;
8. chat `open_task` does not say which ticket it chose;
9. an operator's key choice reuses someone else's ticket;
10. (fix round 1) a task admission refuses anyway (compose off) still costs
    a model call and a Linear read;
11. a create whose answer is lost and whose reconcile finds nothing leaves
    the operator no way to find a late ticket;
12. an unexpected error in the ticket step after the task exists answers
    500 (the operator retries and makes a second task).
"""

import json
from typing import Any

import pytest

from switchboard.core.model_call import ModelResult
from switchboard.linear import ticket_judge
from tests.e2e.compose_harness import REPO, ComposeLinearWorld
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "082_ticket_judge"
H = {"Tailscale-User-Login": "me@example.com"}
SECRET = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


class FakeJudge:
    """The model boundary: `account()` and `ask()`, as ModelClient."""

    def __init__(self) -> None:
        self.replies: list[str] = []
        self.prompts: list[str] = []

    def account(self) -> str | None:
        return "claude-a"

    async def ask(self, prompt: str, **_: Any) -> ModelResult:
        self.prompts.append(prompt)
        return ModelResult(self.replies.pop(0) if self.replies else "")


def reply(ticket: str | None, confidence: Any, reason: str = "same work") -> str:
    return json.dumps({"ticket": ticket, "confidence": confidence, "reason": reason})


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeLinearWorld(tmp_path, monkeypatch, linear={"ticket_judge": True})
    world.start()
    world.judge = FakeJudge()
    world.linear.ticket_model = world.judge
    yield world
    world.stop()


def preview(w, title: str, body: str) -> dict:
    r = w.client.post(
        "/api/tasks/ticket-preview",
        headers=H,
        json={"repo": REPO, "title": title, "body": body},
    )
    assert r.status_code == 200, r.text
    return r.json()


def create(w, title: str, body: str, ticket: str | None = None) -> str:
    payload = {"title": title, "repo": REPO, "body": body, "mode": "deliver"}
    if ticket is not None:
        payload["ticket"] = ticket
    r = w.client.post("/api/tasks", headers=H, json=payload)
    assert r.status_code == 201, r.text
    t = r.json()["id"]
    w.add_ref("tasks", t)
    return t


def facts(w, t: str) -> dict:
    """What the task ended up with: its ticket, its link, its goal."""
    task = w.task(t)
    link = w.rows("SELECT identifier FROM linear_issues WHERE task_id = ?", t)
    vias = [e["via"] for e in w.events(kind="linear.admitted") if e["task"] == t]
    assert vias in ([], [ticket_judge.VIA]), vias
    (dec,) = [e for e in w.events(kind=ticket_judge.DECIDED) if e["subject_id"] == t]
    line = [ln for ln in w.notebook(t).splitlines() if "icket" in ln]
    return {
        "linear_id": task["linear_id"],
        "linked": [r["identifier"] for r in link],
        "decided": {k: dec[k] for k in ("state", "choice", "ticket", "candidates")},
        "notebook": line[-1].strip() if line else None,
    }


def new_issue(w, key: str) -> dict:
    issue = next(i for i in w.linear_fake.issues.values() if i["identifier"] == key)
    return {
        "title": issue["title"],
        "assignee": issue["assignee"],
        "labels": issue["labels"],
        "description": issue["description"],
    }


def short(p: dict) -> dict:
    return {
        "state": p["state"],
        "choice": p["choice"],
        "confidence": p["confidence"],
        "candidates": [[c["key"], c["score"], c["available"]] for c in p["candidates"]],
    }


def test_ticket_judge(w, monkeypatch):
    fake, judge = w.linear_fake, w.judge
    crash = w.issue(
        "Login page crashes on an empty password",
        labelled_by=None,
        assignee=None,
        description="The login form throws when the password field is empty.",
    )
    theirs = w.issue(
        "Signup email validation rejects plus addresses",
        labelled_by=None,
        assignee="ana",
        description="Signup validation refuses plus addresses in email.",
    )
    ask_title = "Fix the login crash on an empty password"
    ask = "The login form crashes when the password is empty; validate it first."

    # 1 off: no Linear call, no model call, no ticket
    w.config.settings.linear.ticket_judge = False
    before = len(fake.requests)
    p = preview(w, ask_title, ask)
    t0 = create(w, ask_title, ask)
    assert p["state"] == "off" and len(fake.requests) == before
    assert not judge.prompts and w.task(t0)["linear_id"] is None
    assert not w.events(kind=ticket_judge.DECIDED)
    w.record("1 off", preview=short(p))
    w.config.settings.linear.ticket_judge = True

    # 2 reuse: the preview judges, the create applies its choice as is
    judge.replies.append(reply(crash.identifier, 0.86, "the same empty-password crash"))
    p = preview(w, ask_title, ask)
    assert p["state"] == "judged" and p["choice"] == crash.identifier, p
    assert p["ticket"]["key"] == crash.identifier
    assert (
        "ticket_ask" in judge.prompts[-1] and "ticket_candidates" in judge.prompts[-1]
    )
    t1 = create(w, ask_title, ask, ticket=p["choice"])
    assert len(judge.prompts) == 1  # the previewed choice is not judged again
    got = facts(w, t1)
    assert got["linear_id"] == crash.identifier and got["linked"] == [crash.identifier]
    assert ask in w.task(t1)["body"]  # the operator's words stay the goal
    assert "SbIssueCreate" not in fake.mutations()
    w.record("2 reuse", preview=short(p), task=got)

    # 3 the reused ticket is now a Switchboard task: never offered again
    t2 = create(w, ask_title + " again", ask)
    got = facts(w, t2)
    assert got["linear_id"] != crash.identifier and got["linear_id"] is not None
    assert got["decided"]["state"] == "no_candidates", got  # no model call
    assert len(judge.prompts) == 1
    made = new_issue(w, got["linear_id"])
    assert made["assignee"] is None and made["labels"] == []  # 3 the poller skips it
    assert made["description"] == ask
    w.record("3 linked ticket unavailable: created", task=got, created=made)

    # 4 low confidence, junk, a key that is not a candidate: a new ticket
    pw_title = "Password reset link expires too early"
    pw = "The password reset email link expires after a minute; make it an hour."
    reset = w.issue(
        "Password reset link expires after one minute",
        labelled_by=None,
        assignee=None,
        description="Reset email links expire too early.",
    )
    for n, answer in enumerate(
        [reply(reset.identifier, 0.5), "I think it is ENG-1", reply("ENG-999", 0.99)]
    ):
        judge.replies.append(answer)
        t = create(w, f"{pw_title} {n}", pw)
        got = facts(w, t)
        assert not judge.replies  # the judge was asked
        assert got["linear_id"] not in (None, reset.identifier), got
        assert got["decided"]["choice"] == "new", got
        w.record(f"4.{n} not reused", answer=answer, task=got)
    # someone else's ticket, named confidently: still a new ticket
    w.issue(
        "Signup plus addresses in the email field",
        labelled_by=None,
        assignee=None,
        description="Allow plus addresses at signup.",
    )
    judge.replies.append(reply(theirs.identifier, 0.99))
    p = preview(
        w, "Signup email validation for plus addresses", "Signup validation rejects"
        " plus addresses in the email field; allow them.",
    )  # fmt: skip
    assert p["choice"] == "new" and "not available" in p["reason"], p
    w.record("4.3 someone else's ticket", preview=short(p), reason=p["reason"])

    # 5 zero candidates: create, no model call
    calls = len(judge.prompts)
    t = create(w, "Dark mode toggle in settings", "Add a dark mode toggle.")
    got = facts(w, t)
    assert got["decided"]["state"] == "no_candidates" and got["linear_id"]
    assert len(judge.prompts) == calls
    w.record("5 zero candidates", task=got)

    # 6 Linear down on the read: the task starts without a ticket
    fake.fail("SbTicketCandidates", "http500", times=2)
    p = preview(w, ask_title, ask)
    assert p["state"] == "linear_down" and p["choice"] == "none", p
    t = create(w, "Billing export to CSV", "Export billing rows as CSV.")
    got = facts(w, t)
    assert got["linear_id"] is None and got["decided"]["state"] == "linear_down"
    assert FakeLinearCanary not in json.dumps(got)
    w.record("6 linear down", preview=short(p), task=got)

    # 7 the create's answer is lost: reconciled by its id, sent once
    fake.fail("SbIssueCreate", "lost")
    sent = fake.mutations().count("SbIssueCreate")
    t = create(w, "Audit log for admin actions", "Record every admin action.")
    got = facts(w, t)
    assert fake.mutations().count("SbIssueCreate") == sent + 1
    assert got["linear_id"] and got["linked"] == [got["linear_id"]], got
    w.record("7 lost create reconciled", task=got)

    # 8 a secret in the text never reaches Linear
    sent = fake.mutations().count("SbIssueCreate")
    t = create(w, "Rotate the deploy token", f"The token {SECRET} leaked; rotate.")
    got = facts(w, t)
    assert got["linear_id"] is None and "possible secret" in got["notebook"], got
    assert fake.mutations().count("SbIssueCreate") == sent
    assert all(SECRET not in i["description"] for i in fake.issues.values())
    w.record("8 secret held", task=got)

    # 9 an operator's key choice is checked too: someone else's is refused
    t = create(w, "Signup plus addresses", "Allow plus addresses.", theirs.identifier)
    got = facts(w, t)
    assert got["linear_id"] is None and "not available" in got["notebook"], got
    w.record("9 key choice unavailable", task=got)

    # 10 chat open_task says which ticket it chose
    rec = w.brain_call(
        "open_task",
        {"repo": REPO, "title": "Profile photo upload", "goal": "Let users upload"
         " a profile photo."},
    )  # fmt: skip
    assert not rec["is_error"], rec
    out = json.loads(rec["result"])
    assert out["ticket"]["choice"] == "new" and out["ticket"]["key"], out
    w.record("10 chat open_task", ticket=out["ticket"])

    # 11 admission's cheap refusals come first: no model call, no Linear read
    w.config.settings.compose.enabled = False
    reads, calls = len(fake.requests), len(judge.prompts)
    r = w.client.post("/api/tasks", headers=H, json={
        "title": "Refused anyway", "repo": REPO, "body": "Compose is off.",
        "mode": "deliver",
    })  # fmt: skip
    assert r.status_code == 422, r.text
    w.config.settings.compose.enabled = True
    # chat: a blank goal is refused by admission, before the judge
    rec = w.brain_call(
        "open_task", {"repo": REPO, "title": "Refused too", "goal": "   "}
    )
    assert rec["is_error"] and "task not opened" in rec["result"], rec
    assert len(fake.requests) == reads and len(judge.prompts) == calls
    w.record("11 refused before the judge", web=r.status_code, chat=rec["result"])

    # 12 the create's answer is lost and the reconcile finds nothing: the
    # notebook names the id a late ticket would have
    fake.fail("SbIssueCreate", "timeout")
    t = create(w, "Session timeout setting", "Make the session timeout configurable.")
    got = facts(w, t)
    (tried,) = [
        e for e in w.events(kind=ticket_judge.CREATE_ATTEMPTED) if e["subject_id"] == t
    ]
    assert got["linear_id"] is None, got
    assert f"may still appear in Linear with id {tried['issue_id']}" in (
        got["notebook"]
    ), got
    got["notebook"] = got["notebook"].replace(tried["issue_id"], "<issue id>")
    w.record("12 lost create, nothing found: the id noted", task=got)

    # 13 an unexpected error after the task exists: 201, no ticket, a note
    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("a bug " + FakeLinearCanary)

    real_link = ticket_judge._link_or_create
    monkeypatch.setattr(ticket_judge, "_link_or_create", broken)
    r = w.client.post("/api/tasks", headers=H, json={
        "title": "Broken ticket step", "repo": REPO, "body": "Anything.",
        "mode": "deliver",
    })  # fmt: skip
    monkeypatch.setattr(ticket_judge, "_link_or_create", real_link)
    assert r.status_code == 201, r.text
    out = r.json()
    w.add_ref("tasks", out["id"])
    assert out["linear_id"] is None and out["note"] == ticket_judge.APPLY_FAILED
    assert FakeLinearCanary not in r.text
    w.record("13 ticket step error: created, no ticket", note=out["note"])
    write_world_artifact(w, ARTIFACT, "judge")


FakeLinearCanary = "FAKE-LINEAR-CANARY-9c41"
