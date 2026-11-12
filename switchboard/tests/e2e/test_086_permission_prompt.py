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
6. (review) A Builder's harmless `rm build/old.log` (same kind, role, repo
   and offer as the waiting `rm -rf`): the two never group, and its Always
   is refused while the `rm -rf` waits, since the grant would auto-allow it.
7. Once the `rm -rf` is denied, the harmless card's Always goes through.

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
HARMLESS = "rm build/old.log"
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
        _, other = w.start_task("Notes 086", mode="code", runtime="claude")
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

        # 6. (review) a harmless request of the same kind, role and repo as
        # the waiting rm -rf: never one group, and its Always is refused while
        # the rm -rf waits (the grant would auto-allow it)
        other_builder = other  # step 3's run (three accounts: three runs)
        opts = w.claude_client(other_builder["id"]).options
        harmless_call = w.call(
            lambda: asyncio.ensure_future(
                opts.can_use_tool("Bash", {"command": HARMLESS}, CTX)
            )
        )
        qok = w.wait(
            lambda: w.call(w.core.pending_question_for, other_builder["id"]),
            "the harmless question",
        )
        feed = w.api("GET", "/api/approvals").json()
        cards = {c["question_id"]: c for c in feed["cards"]}
        assert cards[qok.id]["kind"] == cards[qrm.id]["kind"]
        assert cards[qok.id]["offer"] == cards[qrm.id]["offer"]
        assert cards[qok.id]["destructive"] is False
        assert not any(qrm.id in g["question_ids"] for g in feed["groups"])
        before, events = grant_rows(w), always_events(w)
        refused = w.api("POST", f"/api/approvals/{qok.id}/always")
        assert refused.status_code == 409, refused.text
        assert grant_rows(w) == before and always_events(w) == events
        assert w.call(w.core.get_question, qrm.id).status == "pending"
        assert w.call(w.core.get_question, qok.id).status == "pending"
        w.record(
            "6 a destructive card never groups; Always that would cover it is refused",
            kinds=[cards[qok.id]["kind"], cards[qrm.id]["kind"]],
            groups=[g["question_ids"] for g in feed["groups"]],
            refused=[refused.status_code, "destructive" in refused.json()["detail"]],
            grants=len(grant_rows(w)),
            pending=[w.call(w.core.get_question, q.id).status for q in (qrm, qok)],
        )

        # 7. the rm -rf denied, the harmless card's Always goes through
        r = w.api(
            "POST",
            f"/api/questions/{qrm.id}/answer",
            json={"answer": {"allow": False, "message": "No."}},
        )
        assert r.status_code == 200, r.text
        w.wait(lambda: w.call(asks[DESTROY][1].done), "the Builder's denial")
        r = w.api("POST", f"/api/approvals/{qok.id}/always")
        assert r.status_code == 200, r.text
        got = w.wait(
            lambda: w.call(harmless_call.done) and w.call(harmless_call.result),
            "the harmless Builder goes on",
        )
        w.record(
            "7 once the rm -rf is answered, Always on the harmless card works",
            answered=r.json()["answered_questions"] == [qok.id],
            builder=verdict(got),
            rm=w.call(w.core.get_question, qrm.id).answer,
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "prompt")
