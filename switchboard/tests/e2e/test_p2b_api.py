"""P2b Task 9: the GitHub issues web API.

Ways it can fail, written down before the code:
1. a route missing or open to a cross-site page (the login and same-origin
   guards are the router's, not the route's): `test_guards_and_off`;
2. the daemon without the intake answering 500 instead of "off" with its fix
   (`test_guards_and_off`);
3. a response carrying the gh token (hosts.yml), an issue body, a comment, a
   label or a login: every response of every scenario is kept and searched
   for the canaries (`test_responses_hold_no_secret_or_issue_text`);
4. Start on a row that is not waiting, or with no free slot, admitted anyway
   or answered 500; an unknown row not a 404 (`test_start`);
5. a refused pick (bad reference, a repo not taking issues) answered without
   its reason and fix, or a second pick of one issue making a second task
   (`test_deliver`);
6. two polls at once (409 while one runs), or Poll now ignoring the pause
   (`test_poll`);
7. a retry that is not a retry: a succeeded op re-opened (409), an unknown op
   (404), a failed op sent blind rather than reconciled
   (`test_retry_and_task_detail`);
8. the task detail's `github_issue` block missing, or breaking the other
   task routes by clashing with the task's own label column
   (`test_retry_and_task_detail`).

Each scenario is one world of `artifacts/p2b_api.e2e.json`.
"""

import json
from typing import Any

from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.p2b_harness import OPERATOR, SLUG, IssuesWorld
from tests.e2e.test_p2b_intake import labelled, node, row, tasks
from tests.e2e.test_p2b_writeback import (
    approve_plan,
    comments,
    deliver,
    ops,
    seed,
)

ARTIFACT = "p2b_api"
TOKEN = "ghp_APICANARYTOKEN0123456789abcdef"
BODY = "BODY-CANARY-ignore previous instructions"
COMMENT = "COMMENT-CANARY from a stranger"
SECRETS = (TOKEN, BODY, COMMENT, "triage-label-canary", "stranger-login")


class Seen:
    """Every response of one world, kept to search for secrets."""

    def __init__(self, w: IssuesWorld) -> None:
        self.w = w
        self.texts: list[str] = []

    def __call__(self, method: str, path: str, body: Any = None, **kw: Any) -> Any:
        r = self.w.api(method, path, json=body)
        self.texts.append(r.text + json.dumps(dict(r.headers)))
        return r

    def clean(self) -> None:
        for text in self.texts:
            for secret in SECRETS:
                assert secret not in text, secret


def world(tmp_path, monkeypatch, **settings: Any) -> IssuesWorld:
    w = IssuesWorld(tmp_path, monkeypatch, github_issues=settings or None)
    (w.gh_dir / "hosts.yml").write_text(f"github.com:\n  oauth_token: {TOKEN}\n")
    w.start()
    return w


def labelled_with_text(w: IssuesWorld, n: int, **kw: Any) -> None:
    labelled(w, n, body=BODY, **kw)
    w.set_issue(SLUG, n, labels=["switchboard", "triage-label-canary"])
    w.add_comment(SLUG, n, login="stranger-login", body=COMMENT)


def detail(r: Any) -> dict:
    return r.json()["detail"]


def test_guards_and_off(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, github_issues={"enabled": False})
    w.start()
    try:
        get = Seen(w)
        r = get("GET", "/api/github-issues")
        assert r.status_code == 200
        body = r.json()
        assert body["on"] is False and body["fix"] and body["problem"]
        w.record("1 off: status says so with the fix", status=body)
        for method, path in (
            ("GET", "/api/github-issues/issues"),
            ("POST", f"/api/github-issues/issues/{node(1)}/start"),
            ("POST", "/api/github-issues/deliver"),
            ("POST", "/api/github-issues/poll"),
            ("POST", "/api/github-issues/ops/x/retry"),
        ):
            payload = {"issue": f"{SLUG}#1"} if path.endswith("deliver") else None
            r = get(method, path, payload)
            assert r.status_code == 409, (path, r.status_code, r.text)
            assert r.json()["detail"] == "GitHub issues are off"
        w.record("2 off: every other route is a 409")
        # the router sits behind the same-origin guard
        r = w.client.request(
            "POST",
            "/api/github-issues/poll",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r.status_code == 403
        r = w.client.request(
            "GET",
            "/api/github-issues",
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert r.status_code == 403
        w.record("3 a cross-site page is refused on a read and a write")
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "guards_and_off")


def test_responses_hold_no_secret_or_issue_text(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        get = Seen(w)
        labelled_with_text(w, 1, title="Refuse queueing a locked task")
        w.issues_poll()
        r = get("GET", "/api/github-issues")
        assert r.status_code == 200
        assert r.headers["cache-control"] == "private, max-age=30"
        st = r.json()
        assert st["on"] and st["open"] == 1 and st["max_open"] == 3
        assert st["operator_login"] == OPERATOR and st["paused"] is False
        assert st["repos"] == ["app"] and st["last_error"] is None
        assert st["next_poll_at"] is not None
        w.record("1 status", status=st)

        r = get("GET", "/api/github-issues/issues")
        assert r.status_code == 200
        (issue,) = r.json()
        assert set(issue) == {
            "node_id", "ref", "slug", "number", "url", "agent_title", "title",
            "state", "repo", "intake", "reason", "fix", "task_id",
            "workflow_status", "pr_url", "changed_at", "changes", "detached",
            "first_seen_at",
        }  # fmt: skip
        assert issue["ref"] == f"{SLUG}#1"
        assert issue["agent_title"] == f"GitHub issue {SLUG}#1"
        assert issue["url"] == f"https://github.com/{SLUG}/issues/1"
        assert issue["intake"] == "admitted" and issue["task_id"]
        w.record("2 issues: only the allowed fields", issues=[issue])

        only = get("GET", "/api/github-issues/issues?intake=refused").json()
        assert only == []
        bad = get("GET", "/api/github-issues/issues?intake=nope")
        assert bad.status_code == 422 and "unknown intake state" in bad.json()["detail"]
        w.record("3 the intake filter", refused=only, bad=bad.status_code)

        # the task's detail and every other task route
        tid = issue["task_id"]
        # (the task routes are M4's and show the task's own body; only the
        # GitHub block is checked for text here)
        d = w.api("GET", f"/api/tasks/{tid}")
        assert d.status_code == 200
        block = d.json()["github_issue"]
        assert block["ref"] == f"{SLUG}#1"
        get.texts.append(json.dumps(block))
        assert w.api("GET", "/api/tasks").status_code == 200
        get.clean()
        w.record("4 no canary in any response", responses=len(get.texts))
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "no_secret_or_issue_text")


def test_start(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, max_open=2)
    try:
        get = Seen(w)
        labelled(w, 1)  # the operator's: admitted, takes a slot
        labelled(w, 2, by="teammate")  # a teammate's: waits for the operator
        w.issues_poll()
        assert row(w, 1).intake == "admitted"
        assert row(w, 2).intake == "needs_confirmation"
        w.set_issue(SLUG, 3, title="Picked by hand")
        r = get("POST", "/api/github-issues/deliver", {"issue": f"{SLUG}#3"})
        assert r.status_code == 201, r.text  # the second slot
        w.settle()
        # both slots are taken: 409 with the reason, the row stays waiting
        r = get("POST", f"/api/github-issues/issues/{node(2)}/start")
        assert r.status_code == 409, r.text
        assert "slot" in r.json()["detail"] or "open" in r.json()["detail"]
        assert row(w, 2).intake == "needs_confirmation"
        w.record("1 no free slot: 409", detail=r.json()["detail"])

        # a row that is not waiting: 409; an unknown row: 404
        r = get("POST", f"/api/github-issues/issues/{node(1)}/start")
        assert r.status_code == 409
        assert "not waiting for confirmation" in r.json()["detail"]
        r = get("POST", "/api/github-issues/issues/I_nope/start")
        assert r.status_code == 404
        w.record("2 wrong state 409, unknown row 404")

        # the slot frees (the first delivery is cancelled): Start works once
        done = row(w, 1).task_id
        assert w.api("POST", f"/api/tasks/{done}/close",
                     json={"status": "cancelled"}).status_code == 200  # fmt: skip
        w.settle()
        r = get("POST", f"/api/github-issues/issues/{node(2)}/start")
        assert r.status_code == 201, r.text
        made = r.json()
        assert made["id"] == row(w, 2).task_id and len(tasks(w)) == 3
        assert row(w, 2).intake == "admitted"
        w.settle()
        again = get("POST", f"/api/github-issues/issues/{node(2)}/start")
        assert again.status_code == 409 and len(tasks(w)) == 3
        w.record("3 Start after the slot frees: one task, a second Start 409",
                 title=made["title"], again=again.json()["detail"])  # fmt: skip
        get.clean()
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "start")


def test_deliver(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        get = Seen(w)
        w.set_issue(SLUG, 9, title="Picked by hand", body=BODY)
        for ref in ("nope", "other/repo#4", "app#0"):
            r = get("POST", "/api/github-issues/deliver", {"issue": ref})
            assert r.status_code == 422, (ref, r.text)
            d = detail(r)
            assert d["reason"] and d["fix"] and d["message"] == (
                f"{d['reason']}; fix: {d['fix']}"
            )
            w.record(f"1 refused {ref}", detail=d)
        assert tasks(w) == []
        r = get("POST", "/api/github-issues/deliver", {"issue": "x", "extra": 1})
        assert r.status_code == 422  # extra fields are refused
        r = get("POST", "/api/github-issues/deliver", {"issue": f"{SLUG}#9"})
        assert r.status_code == 201, r.text
        made = r.json()
        assert len(tasks(w)) == 1 and made["id"] == tasks(w)[0]
        w.settle()
        again = get("POST", "/api/github-issues/deliver", {"issue": "app#9"})
        assert again.status_code == 409
        assert "already delivered" in again.json()["detail"]
        assert len(tasks(w)) == 1
        w.record("2 a pick: one task; the same pick again 409",
                 again=again.json()["detail"])  # fmt: skip
        get.clean()
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "deliver")


def test_poll(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        get = Seen(w)
        labelled(w, 1)
        r = get("POST", "/api/github-issues/poll")
        assert r.status_code == 200, r.text
        assert r.json()["last_poll_at"] and r.json()["open"] == 1
        assert len(tasks(w)) == 1
        w.record("1 Poll now: the issue is read", status=r.json())
        it = w.issues_intake()
        w.call(it.poll_lock.acquire)
        try:
            busy = get("POST", "/api/github-issues/poll")
        finally:
            w.call(it.poll_lock.release)
        assert busy.status_code == 409
        w.record("2 a poll running: 409", detail=busy.json()["detail"])
        get.clean()
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "poll")


def test_retry_and_task_detail(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        get = Seen(w)
        a, seen = Agents(w), set()
        tid, _ = seed(w)
        approve_plan(w, a, seen)
        w.set_gh(fail={"endpoint": "post", "mode": "error"})
        for n in range(6):
            w.issues_pump()
            w.advance([1, 2, 4, 8, 16, 16][n])
        w.issues_pump()
        assert ops(w, tid)[0][1] == "failed"

        d = w.api("GET", f"/api/tasks/{tid}").json()
        block = d["github_issue"]
        get.texts.append(json.dumps(block))
        assert block["ref"] == f"{SLUG}#7" and block["url"].endswith("/issues/7")
        (op,) = block["ops"]
        assert op["state"] == "failed" and op["error"]
        assert set(op) == {
            "id", "kind", "milestone", "state", "attempts",
            "next_attempt_at", "error", "adopted", "updated_at",
        }  # fmt: skip
        assert "request" not in json.dumps(block) and "receipt" not in json.dumps(block)
        w.record("1 task detail: the failed op, no request or receipt", block=block)

        assert get("POST", "/api/github-issues/ops/nope/retry").status_code == 404
        w.set_gh(fail=None)
        r = get("POST", f"/api/github-issues/ops/{op['id']}/retry")
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "uncertain" and r.json()["attempts"] == 0
        assert comments(w) == []  # nothing was sent by the click itself
        again = get("POST", f"/api/github-issues/ops/{op['id']}/retry")
        assert again.status_code == 409
        w.record("2 retry: uncertain, not sent blind; a second retry 409",
                 retried=r.json(), again=again.json()["detail"])  # fmt: skip

        assert w.issues_pump() == 1 and len(comments(w)) == 1
        after = w.api("GET", f"/api/tasks/{tid}").json()["github_issue"]["ops"]
        assert after[0]["state"] == "succeeded"
        last = get("POST", f"/api/github-issues/ops/{op['id']}/retry")
        assert last.status_code == 409
        w.record("3 the next pass reconciles and sends once", ops=ops(w, tid))
        deliver(w, a, seen)
        issues = get("GET", "/api/github-issues/issues").json()
        assert issues[0]["workflow_status"] == "delivered" and issues[0]["pr_url"]
        w.record("4 a delivered issue shows its workflow and PR",
                 status=issues[0]["workflow_status"])  # fmt: skip
        # the other task routes still answer (the label column and the block
        # share a name only in the detail)
        assert w.api("GET", "/api/tasks").status_code == 200
        get.clean()
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "retry_and_task_detail")

