"""086 T2: the permission prompt's reads and its "Always allow", end to end
(spec §2, R11 to R16; core/approvals.py, web/approvals_api.py).

The real daemon (M4S's world, as test_chat_approvals.py: the real
ClaudeRuntime with a captured SDK client, the real API); the test plays the
CLI (`can_use_tool`) and the operator.

World `prompt`, the operator's story:
1. A Planner asks for a chained read and a Builder asks to `rm -rf build/`:
   two permission questions wait.
2. The prompt reads each card (`GET /api/approvals/{id}`): Core's heading,
   exact lines and offer, the same card the chat feed shows; the `rm -rf`
   card is marked destructive, the read is not.
3. A question that is not a card (a third run's decision) and an unknown
   id are 404s.
4. "Always allow" on the Planner's card (the client sends only the id)
   creates exactly one grant equal to Core's offer (repo, roles, kinds,
   field by field), answers the Planner's question and nothing else: the
   Builder's `rm -rf` still waits.
5. "Always allow" again on the answered question is refused (409) with
   nothing written: no grant, no event.

Failure modes (written first): the read shows lines other than the feed's
(two sources drift); `destructive` missing or wrong; a non-card read
answers 200 (a disclosure that cannot work); Always grants wider than the
offer (other roles, repos or kinds) or answers a question it does not
cover; Always on an answered question writes a second grant.
"""

import asyncio

from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext

from switchboard.core import grants
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_harness import M4SWorld

ARTIFACT = "permission_prompt_086"
ACCOUNTS = ("claude-a", "claude-b", "claude-c", "codex-a")
CTX = ToolPermissionContext(tool_use_id="tu_e2e")
READ = "cat docs/ledger.md | head -40"
DESTROY = "rm -rf build/"
VIEW = ("heading", "description", "lines", "kind_label", "status", "destructive")


def verdict(got: object) -> str:
    return "allow" if isinstance(got, PermissionResultAllow) else "deny"


def view(card: dict) -> dict:
    return {k: card[k] for k in VIEW} | {
        "offer": card["offer"],
        "role": card["role"],
        "repo": card["repo"],
    }


def grant_rows(w: M4SWorld) -> list[list]:
    return [
        [g.repo, list(g.roles), list(g.kinds), g.created_by]
        for g in w.call(grants.stored, w.core)
    ]


def always_events(w: M4SWorld) -> int:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE kind = 'approval.always'"
        ).fetchone()[0]
    )
    return int(rows)


def test_permission_prompt(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch, claude="capture", accounts=ACCOUNTS)
    w.edit_settings(max_concurrent_runs=4)
    w.start()
    try:
        # 1. a Planner's read and a Builder's rm -rf wait
        _, planner = w.start_task("Ledger 086", mode="plan", body="Read the ledger.")
        _, builder = w.start_task("Cleanup 086", mode="code", runtime="claude")
        asks = {}
        for run, command in ((planner, READ), (builder, DESTROY)):
            opts = w.claude_client(run["id"]).options
            call = w.call(
                lambda o=opts, c=command: asyncio.ensure_future(
                    o.can_use_tool("Bash", {"command": c}, CTX)
                )
            )
            q = w.wait(
                lambda r=run: w.call(w.core.pending_question_for, r["id"]),
                f"the question of {command}",
            )
            asks[command] = (q, call)
        qread, qrm = asks[READ][0], asks[DESTROY][0]
        w.record(
            "1 a Planner's read and a Builder's rm -rf wait",
            questions=[[q.kind, q.body["input"]["command"]] for q in (qread, qrm)],
        )

        # 2. the prompt's read is the feed's card, with Core's mark
        feed = {
            c["question_id"]: c for c in w.api("GET", "/api/approvals").json()["cards"]
        }
        reads = {}
        for q in (qread, qrm):
            r = w.api("GET", f"/api/approvals/{q.id}")
            assert r.status_code == 200, r.text
            reads[q.id] = r.json()
            assert reads[q.id] == feed[q.id]  # one source: the prompt and the chat
        assert reads[qread.id]["destructive"] is False
        assert reads[qrm.id]["destructive"] is True
        assert reads[qrm.id]["lines"] == [f"$ {DESTROY}"]
        assert reads[qread.id]["offer"] is not None
        w.record(
            "2 the prompt reads Core's card; rm -rf is destructive",
            read=view(reads[qread.id]),
            rm=view(reads[qrm.id]),
        )

        # 3. not a card, or not found: 404
        _, other = w.start_task("Notes 086", mode="plan", body="Pick a ledger.")
        decision = w.call(
            w.core.raise_question,
            other["id"],
            "decision",
            {"questions": [{"question": "Which ledger?", "options": []}]},
        )
        not_card = w.api("GET", f"/api/approvals/{decision.id}")
        missing = w.api("GET", "/api/approvals/q_missing_086")
        assert not_card.status_code == 404 and missing.status_code == 404
        w.call(w.core.cancel_question, decision.id)
        w.record(
            "3 a decision and an unknown id are not cards",
            decision=not_card.status_code,
            missing=missing.status_code,
        )

        # 4. Always on the Planner's card: exactly the offer, only its question
        before = grant_rows(w)
        r = w.api("POST", f"/api/approvals/{qread.id}/always")
        assert r.status_code == 200, r.text
        out = r.json()
        got = w.wait(
            lambda: w.call(asks[READ][1].done) and w.call(asks[READ][1].result),
            "the Planner goes on",
        )
        g = w.call(grants.get, w.core, out["grant"]["id"])
        offer = reads[qread.id]["offer"]
        assert g.repo == reads[qread.id]["repo"]
        assert list(g.roles) == [reads[qread.id]["role"]]
        assert list(g.kinds) == offer["kinds"]
        assert out["answered_questions"] == [qread.id]
        assert w.call(w.core.get_question, qrm.id).status == "pending"
        assert not w.call(asks[DESTROY][1].done)
        after = grant_rows(w)
        assert len(after) == len(before) + 1
        w.record(
            "4 Always allow makes the offer's grant and answers only its question",
            grant=[g.repo, list(g.roles), list(g.kinds), g.created_by],
            offer=offer,
            planner=verdict(got),
            answered=len(out["answered_questions"]),
            rm_status=w.call(w.core.get_question, qrm.id).status,
        )

        # 5. Always on the answered question: refused, nothing written
        events = always_events(w)
        again = w.api("POST", f"/api/approvals/{qread.id}/always")
        assert again.status_code == 409, again.text
        assert grant_rows(w) == after
        assert always_events(w) == events
        card = w.api("GET", f"/api/approvals/{qread.id}").json()
        w.record(
            "5 Always on an answered question is refused with nothing written",
            status=again.status_code,
            grants=len(grant_rows(w)),
            card=[card["status"], card["outcome"], card["offer"]],
        )

        # the Builder's rm -rf: denied by the operator (cleanup)
        r = w.api(
            "POST",
            f"/api/questions/{qrm.id}/answer",
            json={"answer": {"allow": False, "message": "No."}},
        )
        assert r.status_code == 200, r.text
        w.wait(lambda: w.call(asks[DESTROY][1].done), "the Builder's denial")
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "prompt")
