"""Several picks on a numbered decision (full-access amendment, t_89d034dd7471).

Operator bug: a decision answered "1 & 2" reached the agent as "1 & 2", and
the agent could not tell what it meant. Now a reply that only names options
by position ("1 & 2", "1,2", "1 and 2"), "both" (exactly two options) or
"all" becomes the options' full labels, joined with ", " in the options'
order, for every channel (Core resolves it in `RunManager.answer`): a
Telegram reply, the chat (the orchestrator's `answer_question` on the
operator's message) and the dashboard's free-text box. Anything else is the
operator's own text, verbatim. The dashboard sends free text alongside the
picks ("a, b — note"); QuestionCard.test.tsx pins the form itself.

One world (`FullAccessWorld`): a real ClaudeRuntime run on `app` asks with
AskUserQuestion (its real `can_use_tool`), a real CodexRuntime run against
the scripted app-server asks with requestUserInput.

Failure modes written down before the code:
1. "1 & 2", "1,2", "both", "all" still reach the agent as typed (the bug);
2. a number past the last option, or "both" on three options, picks
   something anyway (a wrong or missing option) instead of staying text;
3. ambiguous text ("1 or 2") or text that holds a number ("port 8080")
   turned into picks;
4. an option whose label is itself the reply ("2", "all") renamed;
5. duplicates or out-of-order numbers ("2, 1, 2") sent twice or reordered;
6. resolved on one channel only (Telegram) while the chat and the dashboard
   still pass "1 & 2" through;
7. the stored answer differs from what the agent got, or Telegram's ✓ line
   still says "1 & 2";
8. Codex gets the numbers (or nothing) instead of the labels;
9. the dashboard's free text drops the picks, or the picks drop the text.
"""

import asyncio
import json
from typing import Any

from claude_agent_sdk import ToolPermissionContext

from tests.e2e.fa_harness import FullAccessWorld
from tests.e2e.m4_harness import codex_reply, codex_script, operator_reply
from tests.e2e.test_orch_full_control import ok, user_tool

ARTIFACT = "full_access_multipick"
CHECKS = [
    {"label": "Unit tests", "description": "pytest -q"},
    {"label": "E2E tests", "description": "the harness"},
    {"label": "Lint", "description": "ruff"},
]
TWO = [{"label": "Keep the name"}, {"label": "Rename it"}]
NUMBERED = [{"label": "1"}, {"label": "2"}, {"label": "all"}]
CODEX_Q = "Which branches should I rebase?"


def _ask(w: FullAccessWorld, run_id: str, n: int, question: str, options: list) -> Any:
    """The run's AskUserQuestion; returns (pending call, question row)."""
    opts = w.claude_client(run_id).options
    ctx = ToolPermissionContext(tool_use_id=f"tu_pick_{n}")
    body = {"questions": [{"question": question, "options": options,
                           "multiSelect": False}]}  # fmt: skip
    pending = w.call(
        lambda: asyncio.ensure_future(opts.can_use_tool("AskUserQuestion", body, ctx))
    )
    q = w.wait(lambda: w.call(w.core.pending_question_for, run_id), question)
    return pending, q


def _got(w: FullAccessWorld, pending: Any, what: str) -> dict:
    res = w.wait(lambda: w.call(pending.done) and w.call(pending.result), what)
    return res.updated_input["answers"]


def _stored(w: FullAccessWorld, qid: str) -> list:
    row = w.call(
        lambda: w.core.conn.execute(
            "SELECT answer_json, answered_via FROM questions WHERE id = ?", (qid,)
        ).fetchone()
    )
    return [json.loads(row["answer_json"])["answers"], row["answered_via"]]


def _codex_input() -> dict:
    return {
        "request": "item/tool/requestUserInput",
        "name": "u1",
        "params": {
            "threadId": "$thread",
            "turnId": "$turn",
            "itemId": "i1",
            "questions": [
                {
                    "id": "q1",
                    "header": "Rebase",
                    "question": CODEX_Q,
                    "isOther": True,
                    "isSecret": False,
                    "options": [
                        {"label": "main", "description": "the default branch"},
                        {"label": "release/1.2", "description": "the hotfix line"},
                    ],
                }
            ],
        },
    }


def test_full_access_multipick(tmp_path, monkeypatch) -> None:
    w = FullAccessWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    log = codex_script(w, {"turns": [[_codex_input()]]})
    w.start()
    try:
        run = w.start_on("Pick several checks", "app")
        rid = run["id"]
        cases = [
            # (n, channel, reply, question, options)
            (1, "telegram", "1 & 2", "Which checks should I run?", CHECKS),
            (2, "chat", "1,2", "Which checks before the PR?", CHECKS),
            (3, "dashboard", "both", "What about the module name?", TWO),
            (4, "telegram", "all", "Which checks on CI?", CHECKS),
            (5, "telegram", "2, 1, 2", "Which checks first?", CHECKS),
            (6, "telegram", "1 or 2", "Which check matters most?", CHECKS),
            (7, "dashboard", "both", "Which check is optional?", CHECKS),
            (8, "chat", "4", "Which check is slowest?", CHECKS),
            (9, "telegram", "use port 8080", "Which port?", TWO),
            (10, "dashboard", "2", "Which number?", NUMBERED),
            (11, "telegram", "all", "Which word?", NUMBERED),
            (
                12, "dashboard", "Unit tests, Lint — skip the slow ones",
                "Which checks tonight?", CHECKS,
            ),
        ]  # fmt: skip
        rows = []
        for n, channel, reply, question, options in cases:
            sent = len(w.telegram.sent)
            pending, q = _ask(w, rid, n, question, options)
            w.wait(lambda s=sent: len(w.telegram.sent) > s, f"{question} on Telegram")
            edits = len(w.telegram.edits)
            if channel == "telegram":
                operator_reply(w, w.telegram.sent[sent]["message_id"], reply)
            elif channel == "chat":
                ok(user_tool(w, f"answer it: {reply}", "answer_question",
                             {"question_id": q.id,
                              "answer": {"answers": {question: reply}}}))  # fmt: skip
            else:
                r = w.answer(q.id, {"answers": {question: reply}})
                assert r.status_code == 200, r.text
            got = _got(w, pending, question)
            stored, via = _stored(w, q.id)
            assert stored == got, (stored, got)  # failure 7
            row = {"n": n, "via": via, "reply": reply, "agent_got": got[question]}
            if channel == "telegram":
                w.wait(lambda e=edits: len(w.telegram.edits) > e, "the ✓ edit")
                text = json.dumps(w.telegram.edits[edits:], ensure_ascii=False)
                row["telegram_check"] = f"✓ {got[question]}" in text
                assert row["telegram_check"], text
            rows.append(row)

        by_n = {r["n"]: r["agent_got"] for r in rows}
        assert by_n[1] == "Unit tests, E2E tests"  # "1 & 2"
        assert by_n[2] == "Unit tests, E2E tests"  # "1,2" on the chat
        assert by_n[3] == "Keep the name, Rename it"  # "both", two options
        assert by_n[4] == "Unit tests, E2E tests, Lint"  # "all"
        assert by_n[5] == "Unit tests, E2E tests"  # deduped, options' order
        assert by_n[6] == "1 or 2"  # ambiguous: verbatim
        assert by_n[7] == "both"  # three options: verbatim
        assert by_n[8] == "4"  # past the last option: verbatim
        assert by_n[9] == "use port 8080"  # free text
        assert by_n[10] == "2"  # an option's own label wins
        assert by_n[11] == "all"
        assert by_n[12] == "Unit tests, Lint — skip the slow ones"
        w.record("1 Claude: typed picks become the full labels, else verbatim",
                 answers=rows)  # fmt: skip

        # Codex: requestUserInput answered "1 & 2" on Telegram
        sent = len(w.telegram.sent)
        cx = w.start_on("Codex picks", "app", runtime="codex")
        cq = w.wait(
            lambda: w.call(w.core.pending_question_for, cx["id"]), "Codex's question"
        )
        assert cq.kind == "decision"
        w.wait(lambda: len(w.telegram.sent) > sent, "Codex's question on Telegram")
        operator_reply(w, w.telegram.sent[sent]["message_id"], "1 & 2")
        u1 = w.wait(lambda: codex_reply(log, "u1"), "Codex's answer")
        assert u1["result"] == {"answers": {"q1": {"answers": ["main, release/1.2"]}}}
        w.record("2 Codex: '1 & 2' reaches it as both labels",
                 user_input_reply=u1["result"],
                 stored=_stored(w, cq.id))  # fmt: skip
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
