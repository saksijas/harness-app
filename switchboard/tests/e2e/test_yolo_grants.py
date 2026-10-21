"""Yolo mode and scoped permission grants, end to end (core/grants.py).

The real daemon (M4S's world: the real ClaudeRuntime with a captured SDK
client, the real Telegram channel against the fake Bot API, the real
orchestrator tools); the test plays the CLI (`can_use_tool`) and the
operator's phone (Telegram updates).

World `grant`, the operator's story behind this feature:
1. A delivery's Planner (Claude) asks to run a chained Bash command: a
   permission question waits for the operator (as 007 and 008 did).
2. The operator asks the orchestrator to stop being asked; it calls
   `propose_grant`: nothing is granted, the question still waits, and
   Telegram shows "Allow Bash for Planner runs on app without asking?" with
   Grant, Grant for 1 hour and No.
   031 Task 4: that proposal is the path of a message that is not stored;
   on the operator's own stored message a grant applies at once, audited
   (here one for reviewers, so the Planner's question still waits).
3. The operator taps Grant: the grant exists, the waiting question is
   answered by it at once, and the run goes on.
4. The Planner's next chained command runs with no question at all; each
   call the grant answered is a `permission.auto_allowed` event.
5. A web fetch is still denied and a read outside the worktree still asks.

World `yolo`: `repos.yaml` `yolo: true` on app. A delivery's Builder runs a
chained command with no permission question raised, audited under the
config grant `yolo:app`.

Failure modes: a proposal that grants by itself; a waiting question left
waiting after the tap; a later call asked again; no audit; the never-covered
calls answered; the yolo builder asked.
"""

import asyncio
import json  # 031 Task 4

from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)

from switchboard.core import grants
from tests.e2e.m4_harness import CHAT, Agents, to_build_gated, write_world_artifact
from tests.e2e.m4s_harness import M4SWorld

ARTIFACT = "yolo_grants"
ACCOUNTS = ("claude-a", "claude-b", "claude-c", "codex-a")
CTX = ToolPermissionContext(tool_use_id="tu_e2e")
CHAIN = "uv run pytest -q && ruff check . | tee lint.txt"
CHAIN_2 = "git log --oneline -5 && ls src"


def audits(w: M4SWorld, run_id: str) -> list[dict]:
    return [
        {k: e[k] for k in ("grant_id", "tool", "summary")}
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "permission.auto_allowed"
    ]


def questions(w: M4SWorld, run_id: str) -> list[list]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT kind, status, answered_by FROM questions WHERE run_id = ?"
            " ORDER BY rowid",
            (run_id,),
        ).fetchall()
    )
    return [[r["kind"], r["status"], r["answered_by"]] for r in rows]


def verdict(got: object) -> str:
    return "allow" if isinstance(got, PermissionResultAllow) else "deny"


def test_yolo_grants_grant(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch, claude="capture", accounts=ACCOUNTS)
    w.edit_settings(max_concurrent_runs=4)
    w.start()
    try:
        a = Agents(w)
        tid = w.admit("Queue 409 (grants)", "Make POST /queue answer 409.")
        plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
        prun = w.wait(lambda: w.run_of(plan), "the plan run row")
        options = w.claude_client(prun["id"]).options

        # 1. the Planner asks: a permission question waits
        call = w.call(
            lambda: asyncio.ensure_future(
                options.can_use_tool("Bash", {"command": CHAIN}, CTX)
            )
        )
        q = w.wait(
            lambda: w.call(w.core.pending_question_for, prun["id"]),
            "the permission question",
        )
        assert q.kind == "permission"
        w.record(
            "1 the Planner's chained command waits for the operator",
            question=[q.kind, q.body["tool"], q.body["input"]["command"]],
        )

        # 2. the orchestrator proposes; nothing is granted yet
        tools = w.brain.tools
        sent_before = len(w.telegram.sent)

        # 031 Task 4: the operator's own stored message grants at once
        asked = w.call(
            w.core.record_message, "user_to_orch", "web",
            "let the reviewers run Bash for an hour",
        )  # fmt: skip

        async def direct() -> dict:
            with tools.in_wake("user_message", asked.id):
                return await tools.propose_grant(
                    {
                        "scope": {"repo": "app", "roles": ["reviewer"],
                                  "kinds": ["bash"]},
                        "reason": "the operator asked",
                    }
                )  # fmt: skip

        made = json.loads(w.call(direct)["content"][0]["text"])
        assert made["status"] == "active" and made["choice"] == "hour"
        acted = [
            e for e in w.call(w.core.events_for, "orchestrator", "orchestrator")
            if e["kind"] == "operator_ask.acted"
        ]  # fmt: skip
        assert [e["message_text"] for e in acted] == [asked.text]
        # end 031 Task 4

        async def propose() -> dict:
            # 031 Task 4: a message id that is not stored: the proposal only
            with tools.in_wake("user_message", "m_e2e"):
                return await tools.propose_grant(
                    {
                        "scope": {"repo": "app", "roles": ["planner"],
                                  "kinds": ["bash"]},
                        "reason": "the operator asked to stop approving Bash",
                    }
                )  # fmt: skip

        out = w.call(propose)
        assert not out.get("is_error"), out
        # 031 Task 4: the reviewers' grant is in force; the proposal is not
        [proposal] = [
            g for g in w.call(grants.stored, w.core) if g.status == "proposed"
        ]
        in_force = w.call(grants.active, w.core, w.config)
        assert [g.describe() for g in in_force] == ["Bash for Reviewer runs on app"]
        assert not any(g.covers("app", "planner", "bash") for g in in_force)
        # end 031 Task 4
        assert w.call(w.core.get_question, q.id).status == "pending"
        msg = w.wait(
            lambda: next(
                (m for m in w.telegram.sent[sent_before:] if "proposed" in m["text"]),
                None,
            ),
            "the proposal on Telegram",
        )
        labels = [b["text"] for b in msg["buttons"][0]]
        assert labels == ["Grant", "Grant for 1 hour", "No"]
        w.record(
            "2 propose_grant: a proposal only; the question still waits",
            telegram=msg["text"].splitlines()[:2],
            buttons=labels,
            # 031 Task 4: the stored message's grant, applied at once
            grants_in_force=[g.describe() for g in in_force],
            direct=[made["status"], made["granted"], len(acted)],
            # end 031 Task 4
            question_status="pending",
        )

        # 3. the operator taps Grant: the waiting question is answered
        w.telegram.updates.append(
            [
                {
                    "update_id": 7001,
                    "callback_query": {
                        "id": "cb_grant",
                        "from": {"id": CHAT},
                        "data": f"g:{proposal.id}:grant",
                        "message": {
                            "message_id": msg["message_id"],
                            "chat": {"id": CHAT, "type": "private"},
                        },
                    },
                }
            ]
        )
        first = w.wait(lambda: w.call(call.done) and w.call(call.result), "the answer")
        assert verdict(first) == "allow"
        granted = w.call(grants.get, w.core, proposal.id)
        assert granted.status == "active" and granted.expires_at is None
        w.record(
            "3 the tap creates the grant and answers the waiting question",
            grant=[granted.status, granted.describe(), granted.created_by],
            ack=w.telegram.acks[-1][1],
            first_call=verdict(first),
        )

        # 4. the next chained command: no question at all
        second = w.call(options.can_use_tool, "Bash", {"command": CHAIN_2}, CTX)
        assert verdict(second) == "allow"
        # 5. never covered: web denied, a read outside the worktree asks
        fetch = {"url": "https://x.example"}
        web = w.call(options.can_use_tool, "WebFetch", fetch, CTX)
        assert isinstance(web, PermissionResultDeny)
        outside = w.call(
            lambda: asyncio.ensure_future(
                options.can_use_tool("Read", {"file_path": "~/.ssh/id_ed25519"}, CTX)
            )
        )
        q2 = w.wait(
            lambda: w.call(w.core.pending_question_for, prun["id"]),
            "the outside-read question",
        )
        r = w.api("POST", f"/api/questions/{q2.id}/answer",
                  json={"answer": {"allow": False}})  # fmt: skip
        assert r.status_code == 200, r.text
        assert verdict(w.wait(lambda: w.call(outside.done) and w.call(outside.result),
                              "the outside read")) == "deny"  # fmt: skip
        trail = audits(w, prun["id"])
        assert [x["summary"] for x in trail] == [f"Bash: {CHAIN}", f"Bash: {CHAIN_2}"]
        assert {x["grant_id"] for x in trail} == {proposal.id}
        w.record(
            "4-5 later calls run unasked and are audited; the never-covered ask",
            second_call=verdict(second),
            web_fetch=verdict(web),
            outside_read=[q2.body["tool"], "asked", "denied by the operator"],
            questions=questions(w, prun["id"]),
            audit=trail,
            grant_events=[
                e["kind"] for e in w.call(w.core.events_for, "grant", proposal.id)
            ],
        )
        a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
        a.finish(prun)
        w.wait(w.question, "the plan gate")
        del tid
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "grant")


def test_yolo_grants_yolo(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch, claude="capture", accounts=ACCOUNTS)
    w.edit_settings(max_concurrent_runs=4)
    w.edit_repo(yolo=True)
    w.start()
    try:
        a = Agents(w)
        f = to_build_gated(w, a, "Queue 409 (yolo)")
        brun = f["build_run"]
        options = w.claude_client(brun["id"]).options
        got = w.call(options.can_use_tool, "Bash", {"command": CHAIN}, CTX)
        assert verdict(got) == "allow"
        web = w.call(options.can_use_tool, "WebSearch", {"query": "x"}, CTX)
        assert isinstance(web, PermissionResultDeny)
        trail = audits(w, brun["id"])
        assert trail == [{"grant_id": "yolo:app", "tool": "Bash",
                          "summary": f"Bash: {CHAIN}"}]  # fmt: skip
        assert questions(w, brun["id"]) == []
        w.record(
            "1 yolo: the Builder's chained command runs with no question",
            chained=verdict(got),
            web_search=verdict(web),
            questions=questions(w, brun["id"]),
            audit=trail,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "yolo")
