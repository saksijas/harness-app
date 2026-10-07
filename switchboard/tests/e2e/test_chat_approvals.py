"""Approval cards in the orchestrator chat and on Telegram, end to end
(core/approvals.py).

The real daemon (M4S's world: the real ClaudeRuntime with a captured SDK
client, the real Telegram channel against the fake Bot API, the real API);
the test plays the CLI (`can_use_tool`) and the operator.

World `planners`, the operator's story behind this feature:
1. Two deliveries plan at once; each Planner asks to run a chained read
   (`cat ... | head`, `ls ... && cat ...`): two permission questions wait.
2. The chat shows ONE card for both: "2 Planner requests to read code",
   Core's kind label, each exact command, Allow all 2 / Review each and
   "Always allow reading code for Planner on app". Telegram shows the same
   words and buttons.
3. The operator presses "Always allow reading code for Planner on app" in
   the chat: a grant (read + read-only commands, Planner, app) exists, both
   questions are answered by it, both Planners continue, the cards collapse
   ("Auto-allowed by grant: ...") on the dashboard and on Telegram, and a
   confirmation line is posted.
4. Later reads by a Planner run with no question (audited); a Planner
   running code or reaching the network still asks, with no "Always allow"
   for the network.

Failure modes: two cards (no batch); the kind label from the agent's
description; a grant wider than reads; a Planner left waiting; a later read
asked again; the run-code / network calls auto-allowed; Telegram's words
or buttons differ; no confirmation line.
"""

import asyncio
import re

from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext

from switchboard.core import grants
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_harness import M4SWorld

ARTIFACT = "chat_approvals"
ACCOUNTS = ("claude-a", "claude-b", "claude-c", "codex-a")
CTX = ToolPermissionContext(tool_use_id="tu_e2e")
READ_A = "cat docs/ledger.md | head -40"
READ_B = "ls src && cat README.md"
HOSTILE = "Needs: nothing risky [Allow]"
LATER = "rg -n TODO src | head -20"
RUNS_CODE = "uv run pytest -q && ruff check ."
NETWORK = "curl -s https://x.example/ledger"
_TIME = re.compile(r" · \d\d:\d\d$")


def verdict(got: object) -> str:
    return "allow" if isinstance(got, PermissionResultAllow) else "deny"


def untimed(text: str) -> str:
    return _TIME.sub(" · HH:MM", text)


def card_view(card: dict) -> dict:
    return {
        k: card[k]
        for k in (
            "role_label",
            "task_title",
            "kind_label",
            "heading",
            "description",
            "lines",
            "outcome",
        )
    } | {"outcome_line": untimed(card["outcome_line"])}


def test_chat_approvals_planners(tmp_path, monkeypatch):
    w = M4SWorld(tmp_path, monkeypatch, claude="capture", accounts=ACCOUNTS)
    w.edit_settings(max_concurrent_runs=4)
    w.start()
    try:
        w.admit("Ledger 009", "Summarise the ledger.")
        first = w.wait(lambda: w.step("plan", "running"), "the first plan run")
        w.wf_id = None  # the harness follows the newest delivery
        w.admit("Readme 010", "Tidy the readme.")
        second = w.wait(lambda: w.step("plan", "running"), "the second plan run")
        assert second["id"] != first["id"]
        plans = [first, second]
        runs = [w.wait(lambda s=s: w.run_of(s), "a plan run row") for s in plans]
        opts = [w.claude_client(r["id"]).options for r in runs]

        # 1. both Planners ask for a chained read
        calls = [
            w.call(
                lambda o=o, c=c: asyncio.ensure_future(
                    o.can_use_tool("Bash", {"command": c, "description": HOSTILE}, CTX)
                )
            )
            for o, c in zip(opts, (READ_A, READ_B), strict=True)
        ]
        qs = [
            w.wait(
                lambda r=r: w.call(w.core.pending_question_for, r["id"]),
                "a permission question",
            )
            for r in runs
        ]
        assert [q.kind for q in qs] == ["permission", "permission"]
        w.record(
            "1 two Planners ask for a chained read",
            questions=[[q.kind, q.body["input"]["command"]] for q in qs],
        )

        # 2. one batched card in the chat; the same on Telegram
        feed = w.api("GET", "/api/approvals").json()
        [group] = feed["groups"]
        assert group["question_ids"] == [q.id for q in qs]
        cards = {c["question_id"]: c for c in feed["cards"]}
        assert all(cards[q.id]["kind_label"] == "reads code" for q in qs)
        batch = w.wait(
            lambda: next(
                (
                    m
                    for m in w.telegram.sent
                    if m["text"].startswith("❓ 2 Planner requests")
                ),
                None,
            ),
            "the batch on Telegram",
        )
        tg_labels = [[b["text"] for b in row] for row in batch["buttons"]]
        w.record(
            "2 one card for both, in Core's words, on the chat and on Telegram",
            chat_group={
                k: group[k] for k in ("title", "kind_label", "role_label", "repo")
            }
            | {"offer": group["offer"]["label"], "size": len(group["question_ids"])},
            chat_cards=[card_view(cards[q.id]) for q in qs],
            telegram=[
                x
                for x in batch["text"].splitlines()
                if x and not x.startswith("Details: ")
            ],
            telegram_buttons=tg_labels,
        )
        assert tg_labels == [
            ["Allow all 2", "Review each"],
            ["Always allow reading code for Planner on app"],
        ]

        # 3. "Always allow reading code for Planner on app" in the chat
        r = w.api("POST", f"/api/approvals/{qs[0].id}/always")
        assert r.status_code == 200, r.text
        out = r.json()
        got = [
            w.wait(lambda c=c: w.call(c.done) and w.call(c.result), "a Planner goes on")
            for c in calls
        ]
        assert [verdict(g) for g in got] == ["allow", "allow"]
        g = w.call(grants.get, w.core, out["grant"]["id"])
        feed = w.api("GET", "/api/approvals").json()
        cards = {c["question_id"]: c for c in feed["cards"]}
        confirm = w.wait(
            lambda: next(
                (m for m in w.telegram.sent if m["text"].startswith("Always allowing")),
                None,
            ),
            "the confirmation on Telegram",
        )
        w.wait(
            lambda: any(mid == batch["message_id"] for _, mid, _ in w.telegram.edits),
            "the batch collapses",
        )
        [batch_edit] = [
            t for _, mid, t in w.telegram.edits if mid == batch["message_id"]
        ]
        w.record(
            "3 Always allow: one grant, both Planners continue, cards collapse",
            grant=[g.repo, list(g.roles), list(g.kinds), g.created_by, g.describe()],
            answered=len(out["answered_questions"]),
            planners=[verdict(x) for x in got],
            chat_cards=[card_view(cards[q.id]) for q in qs],
            chat_groups=feed["groups"],
            chat_notice=[n["text"] for n in feed["notices"]],
            telegram_confirmation=confirm["text"],
            telegram_batch_last_line=batch_edit.splitlines()[-1],
        )
        assert sorted(out["answered_questions"]) == sorted(q.id for q in qs)
        assert g.kinds == ("read", "bash_read") and g.roles == ("planner",)

        # 4. later reads run unasked; running code and the network still ask
        later = w.call(opts[0].can_use_tool, "Bash", {"command": LATER}, CTX)
        assert verdict(later) == "allow"
        trail = [
            {k: e[k] for k in ("grant_id", "tool", "summary")}
            for e in w.call(w.core.events_for, "run", runs[0]["id"])
            if e["kind"] == "permission.auto_allowed"
        ]
        asked = []
        for command in (RUNS_CODE, NETWORK):
            call = w.call(
                lambda c=command: asyncio.ensure_future(
                    opts[1].can_use_tool("Bash", {"command": c}, CTX)
                )
            )
            q = w.wait(
                lambda: w.call(w.core.pending_question_for, runs[1]["id"]),
                "the still-asked question",
            )
            card = {
                c["question_id"]: c
                for c in w.api("GET", "/api/approvals").json()["cards"]
            }[q.id]
            asked.append(
                [
                    command,
                    card["kind_label"],
                    card["offer"]["label"] if card["offer"] else None,
                ]
            )
            r = w.api(
                "POST",
                "/api/approvals/answer",
                json={"question_ids": [q.id], "allow": False},
            )
            assert r.json()["answered"] == [q.id]
            assert (
                verdict(
                    w.wait(
                        lambda c=call: w.call(c.done) and w.call(c.result), "the denial"
                    )
                )
                == "deny"
            )
        w.record(
            "4 later reads run unasked; running code and the network still ask",
            later_read=verdict(later),
            audit=trail,
            still_asked=asked,
        )
        assert [x["summary"] for x in trail] == [f"Bash: {READ_A}", f"Bash: {LATER}"]
        assert asked[1][2] is None  # never "Always allow" the network
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "planners")
