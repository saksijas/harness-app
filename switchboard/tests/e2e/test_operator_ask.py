"""031 Task 4 (B-R33, F7): the operator's ask for connector writes and
grants. On the operator's own chat message a connector write runs and a
grant applies at once, each with an `operator_ask.acted` row holding the
operator's exact stored message; a write the orchestrator starts on its own
(an agent wake) still asks the operator's Allow.

Failure modes, written down before the code:
1. a tap still asked on the operator's wake (a connector card, a Grant
   proposal);
2. no tap on an agent wake: the orchestrator's own write runs unasked, or
   writes an `operator_ask.acted` row;
3. connectors missing from agent wakes (strict MCP on in a task-event
   session);
4. an audit row missing, or holding the orchestrator's words instead of the
   operator's stored message; the tool input stored instead of its sha256;
5. a grant applied for `choice: "no"`, outside the operator's message, or
   without its audit row (a message that is not stored falls back to the
   proposal);
6. a grant that leaves the permission questions it covers waiting.

What is real: the daemon, Core, the orchestrator and (worlds `write` and
`agent_wake`) its real `ClaudeBrain` with the CLI faked as in
`test_connectors` (its `can_use_tool` is the one under test). World `grant`
is `ComposeWorld`, whose scripted brain calls the real tools.
Artifact `operator_ask.e2e.json`, one world per test.
"""

import json
from typing import Any

from switchboard.compose import admit
from switchboard.core import connector_approvals, grants
from switchboard.orchestrator import operator_ask
from switchboard.orchestrator.agent import WakeEvent
from switchboard.orchestrator.policy import TASK_WAKE
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.m4s_security_harness import record
from tests.e2e.test_connectors import (
    CANARY,
    CONNECTORS,
    CREATE,
    ConnectorWorld,
    approval_rows,
    card_message,
    chat,
    next_pending,
    pending,
    tap,
)

ART = "operator_ask"
ASK = "file a Linear issue for the flaky test"
GRANT_ASK = "let the builder run pnpm for an hour"
SCOPE = {"repo": "app", "roles": ["builder"], "kinds": ["bash"]}
GRANT = {"scope": SCOPE, "reason": "the operator asked"}
# 057: task wakes are slim (no connectors) by default; these worlds test the
# connector path, so they run with wake_slim off.
SETTINGS = {"connectors": CONNECTORS, "compose": {"enabled": True, "wake_slim": False}}


def acted(w: Any) -> list[dict[str, Any]]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT subject_type, subject_id, data_json FROM events WHERE kind = ?"
            " ORDER BY id",
            (operator_ask.ACTED,),
        ).fetchall()
    )
    return [
        {
            "subject": [r["subject_type"], r["subject_id"]],
            **json.loads(r["data_json"]),
        }
        for r in rows
    ]


def stored_text(w: Any) -> str:
    """Every row a connector call could have left its input in."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events UNION ALL SELECT input_sha256"
            " FROM connector_approvals"
        ).fetchall()
    )
    return json.dumps([r[0] for r in rows])


# --- the operator's own message: a connector write --------------------------------


def test_operator_ask_connector_write_and_grant(tmp_path, monkeypatch):
    w = ConnectorWorld(tmp_path, monkeypatch, settings=SETTINGS)
    w.start()
    try:
        tool_input = {"title": f"{CANARY}-flaky", "team": "ENG"}
        w.script.append([(CREATE, tool_input)])
        chat(w, ASK)
        w.wait(lambda: len(w.results) == 1, "the write")
        cli = w.clis[-1]
        assert cli.kind is None and cli.options.strict_mcp_config is False
        assert w.results == [[CREATE, "PermissionResultAllow"]]
        assert approval_rows(w) == [] and pending(w) == []  # no tap asked
        [row] = acted(w)
        message = w.call(w.core.get_message, row["message_id"])
        assert row["action"] == "connector_write" and row["task_id"] is None
        assert row["message_text"] == ASK == message.text  # the operator's words
        assert message.direction == "user_to_orch"
        assert row["detail"] == {
            "tool": CREATE,
            "connector": "Linear",
            "input_sha256": connector_approvals.input_sha256(tool_input),
        }
        assert row["subject"] == ["orchestrator", "orchestrator"]
        assert CANARY not in stored_text(w)  # the input as its sha256 only
        record(
            w,
            "1 the operator's message: the write runs, no card, audited",
            calls=w.results,
            approvals=approval_rows(w),
            acted=row,
        )
        write_world_artifact(w, ART, "write")
    finally:
        w.stop()


# --- an agent wake: the orchestrator's own write asks Allow --------------------------


def test_orchestrator_initiated_connector_write_asks_allow(tmp_path, monkeypatch):
    w = ConnectorWorld(tmp_path, monkeypatch, settings=SETTINGS)
    w.start()
    try:
        got = w.call(
            admit.admit_composed, w.core, w.config, title="Add login",
            repo="app", goal="Add login, tested", started_by="operator",
            origin="dashboard",
        )  # fmt: skip
        assert got.error is None, got.error
        t = got.task.id
        seen: set[str] = set()
        w.task_script.append(
            [
                (CREATE, {"title": f"{CANARY}-1"}),
                (CREATE, {"title": f"{CANARY}-2"}),
            ]
        )
        event = WakeEvent(TASK_WAKE, f"task {t}: agent wake", task_ids=(t,))
        w.call(w.app.state.orchestrator.submit, event)
        first = next_pending(w, seen)
        cli = next(c for c in w.clis if c.kind == TASK_WAKE)
        assert cli.options.strict_mcp_config is False  # Linear loads (F7)
        assert cli.toggled == [["claude_ai_Gmail", False]]
        assert [r["status"] for r in approval_rows(w)] == ["pending"]
        assert w.results == []  # nothing runs before the answer
        tap(w, card_message(w, first["id"]), "Deny")
        second = next_pending(w, seen)
        assert w.results == [[CREATE, "PermissionResultDeny"]]
        tap(w, card_message(w, second["id"]), "Allow")
        w.wait(lambda: len(w.results) == 2, "the second write")
        assert w.results == [
            [CREATE, "PermissionResultDeny"],
            [CREATE, "PermissionResultAllow"],
        ]
        rows = approval_rows(w)
        assert [r["status"] for r in rows] == ["denied", "allowed"]
        assert acted(w) == []  # the orchestrator's own write is no operator ask
        record(
            w,
            "1 an agent wake: connectors load, each write waits for the tap",
            strict_mcp_config=cli.options.strict_mcp_config,
            calls=w.results,
            approvals=[[r["status"], r["via"]] for r in rows],
            acted=acted(w),
        )
        write_world_artifact(w, ART, "agent_wake")
    finally:
        w.stop()


# --- grants --------------------------------------------------------------------------


def test_operator_ask_grant(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.start()
    try:
        got = w.brain_user_wake(
            GRANT_ASK, calls=[("propose_grant", {**GRANT, "choice": "hour"})]
        )
        assert not got["is_error"], got
        out = json.loads(got["result"])
        [g] = w.call(grants.stored, w.core)
        assert out["proposal_id"] == g.id and out["status"] == "active"
        assert out["choice"] == "hour" and out["expires_at"] == g.expires_at
        assert g.status == "active" and g.expires_at is not None
        assert g.created_by == "operator_ask"
        [row] = acted(w)
        assert row["action"] == "grant" and row["message_text"] == GRANT_ASK
        assert row["detail"] == {"grant_id": g.id, "scope": SCOPE, "choice": "hour"}
        assert not any("proposed" in m["text"] for m in w.telegram.sent)  # no tap
        w.record(
            "1 the operator's message: the grant applies at once, audited",
            result=out,
            grant=[g.status, g.describe(), g.created_by],
            acted=row,
        )

        # choice grant (no expiry); no choice is an hour
        forever = w.brain_user_wake(
            "grant it for good", calls=[("propose_grant", {**GRANT, "choice": "grant"})]
        )
        default = w.brain_user_wake("and once more", calls=[("propose_grant", GRANT)])
        kept = [json.loads(x["result"]) for x in (forever, default)]
        assert [(k["choice"], k["expires_at"] is None) for k in kept] == [
            ("grant", True),
            ("hour", False),
        ]
        # "no" is refused, nothing stored; outside the operator's message too
        before = len(w.call(grants.stored, w.core))
        no = w.brain_user_wake(
            "no grant", calls=[("propose_grant", {**GRANT, "choice": "no"})]
        )
        assert no["is_error"], no
        t = w.open_composed("Add login", "Add login, tested")
        agent = w.brain_task_wake(t, calls=[("propose_grant", GRANT)])
        assert agent["is_error"] and "user message" in agent["result"], agent
        assert len(w.call(grants.stored, w.core)) == before
        assert len(acted(w)) == 3
        w.record(
            "2 grant and the default hour; no and an agent wake refused",
            choices=[[k["choice"], k["expires_at"] is None] for k in kept],
            refused=[no["result"], agent["result"]],
        )

        # a message that is not stored: the proposal, as before
        tools = w.brain.tools

        async def unstored() -> dict:
            with tools.in_wake("user_message", "m_000000000000"):
                return await tools.propose_grant(GRANT)

        proposal = w.call(unstored)
        assert not proposal.get("is_error"), proposal
        made = json.loads(proposal["content"][0]["text"])
        assert made["status"] == "proposed"
        assert w.call(grants.get, w.core, made["proposal_id"]).status == "proposed"
        assert len(acted(w)) == 3
        w.wait(
            lambda: any("proposed" in m["text"] for m in w.telegram.sent),
            "the proposal on Telegram",
        )
        w.record("3 an unstored message: a proposal only", result=made)
        write_world_artifact(w, ART, "grant")
    finally:
        w.stop()
