# switchboard/tests/test_grants.py
"""Scoped permission grants (core/grants.py) and their surfaces: Core's
store, RunManager.apply_grants, the orchestrator's propose_grant, the API,
Telegram and the CLI.

Failure modes written down before the code:
1. matching: a grant for one repo, role or kind covers another (a missing
   axis check), or `*` on one axis widens another;
2. expiry: an expired grant still answers, or a grant with an expiry in the
   past is accepted;
3. revoke: a revoked grant still answers; a repos.yaml yolo grant "revoked"
   in the database (it lives in the file);
4. the never-covered list: under a (*, *, *) grant a web tool, a changed
   Skill, an edit outside the worktree or AskUserQuestion is answered;
5. propose_grant creates a grant (or a proposal that matches) before the
   operator taps; it runs outside a user-message wake; the orchestrator can
   answer its own proposal or create a grant directly;
   031 Task 4 (B-R33, F27): on the operator's own stored message it grants
   at once; it does so without an operator_ask row, for `choice: "no"`, or
   when the message is not stored (the proposal-only path), or leaves the
   questions it covers waiting;
6. pending questions: a grant made while permission questions wait leaves
   them waiting, answers ones it does not cover (another role, a Codex run,
   a Skill question), or answers without an audit event;
7. a tap on a proposal creates the wrong expiry (1 hour), a second tap
   changes it again, No grants anything;
8. the API, Telegram or CLI accept an unknown repo, role or kind, or a
   foreign Telegram chat creates a grant.
"""

import asyncio
import json  # 031 Task 4
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.cli import main
from switchboard.core import grants, hook_guard
from switchboard.core.service import Core
from switchboard.core.store import connect, utcnow
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.policy import decide
from switchboard.web.api import api_router
from tests.telegram_fakes import CHAT, make_env

H = {"Tailscale-User-Login": "me@example.com"}


class Clock:
    def __init__(self) -> None:
        self.now = utcnow()

    def __call__(self):
        return self.now


@pytest.fixture
def env(tmp_path, config):
    config.settings.max_concurrent_runs = 8
    for account in config.accounts:
        account.max_runs = 4
    e = make_env(tmp_path, config)
    e.clock_ = Clock()
    e.core.clock = e.clock_
    return e


def find(env, repo="app", role="planner", kind="bash"):
    return grants.find(env.core, env.manager.config, repo, role, kind)


# --- 1-3: matching, expiry, revoke ---------------------------------------------


def test_each_scope_axis_matches_on_its_own(env) -> None:
    g = grants.create(
        env.core, repo="app", roles=["planner"], kinds=["bash"], by="test"
    )
    assert find(env) == g.id
    assert find(env, repo="web") is None
    assert find(env, role="builder") is None
    assert find(env, kind="read") is None
    star = grants.create(env.core, repo="*", roles="*", kinds=["read"], by="test")
    assert find(env, repo="web", role="builder", kind="read") == star.id
    assert find(env, repo="web", role="builder", kind="bash") is None


def test_bad_scopes_are_refused(env) -> None:
    aliases = ("app",)
    for kw in (
        {"repo": "nope", "roles": "*", "kinds": "*"},
        {"repo": "app", "roles": ["chef"], "kinds": "*"},
        {"repo": "app", "roles": "*", "kinds": ["web"]},
        {"repo": "app", "roles": [], "kinds": "*"},
        {"repo": "", "roles": "*", "kinds": "*"},
    ):
        with pytest.raises(grants.GrantError):
            grants.create(env.core, by="test", repos=aliases, **kw)
    with pytest.raises(grants.GrantError, match="past"):
        grants.create(env.core, repo="app", roles="*", kinds="*", by="test",
                      expires_at=env.clock_.now - timedelta(seconds=1))  # fmt: skip
    assert grants.stored(env.core) == []


def test_expiry(env) -> None:
    g = grants.create(env.core, repo="app", roles="*", kinds="*", by="test",
                      expires_at=env.clock_.now + timedelta(minutes=5))  # fmt: skip
    assert find(env) == g.id
    env.clock_.now += timedelta(minutes=5)
    assert find(env) is None
    assert grants.active(env.core) == []


def test_revoke_stops_auto_answers(env) -> None:
    g = grants.create(env.core, repo="app", roles="*", kinds="*", by="test")
    assert find(env) == g.id
    grants.revoke(env.core, g.id, by="test")
    assert find(env) is None
    with pytest.raises(grants.GrantError, match="already revoked"):
        grants.revoke(env.core, g.id, by="test")
    env.manager.config.repos[0].yolo = True
    assert find(env) == "yolo:app"
    with pytest.raises(grants.GrantError, match=r"repos\.yaml"):
        grants.revoke(env.core, "yolo:app", by="test")
    kinds = [e["kind"] for e in env.core.events_for("grant", g.id)]
    assert kinds == ["grant.created", "grant.revoked"]


# --- 4: never covered ----------------------------------------------------------


def test_the_never_covered_list_still_asks_under_a_star_grant(
    env, tmp_path, monkeypatch
) -> None:
    grants.create(env.core, repo="*", roles="*", kinds="*", by="test")

    def granted(kind):
        return find(env, kind=kind)

    def d(tool, tool_input):
        return decide(tool, tool_input, tmp_path, (), "build",
                      granted=granted, unsandboxed=frozenset())  # fmt: skip

    assert d("WebFetch", {"url": "https://x"}).kind == "deny"
    assert d("WebSearch", {"query": "x"}).kind == "deny"
    monkeypatch.setattr(hook_guard, "dirs_differ", lambda cwd: True)
    assert d("Skill", {"skill": "deploy"}).kind == "ask"
    assert d("Edit", {"file_path": "/etc/hosts"}).kind == "ask"
    assert d("Write", {"file_path": ".claude/settings.json"}).kind == "ask"
    assert d("AskUserQuestion", {"questions": []}).reason == ""  # routed
    assert d("Bash", {"command": "ls && pwd"}).kind == "allow"


# --- 5, 7: proposals --------------------------------------------------------------


def make_tools(env):
    sent: list[str] = []

    async def send(text: str) -> None:
        sent.append(text)

    return OrchestratorTools(env.manager, send), sent


async def test_propose_grant_creates_nothing_without_the_operators_tap(env) -> None:
    tools, _ = make_tools(env)
    args = {
        "scope": {"repo": "app", "roles": ["planner"], "kinds": ["bash"]},
        "reason": "the user is tired of approving",
    }
    # outside a user-message wake: refused, nothing stored
    for kind in (None, "run_idle", "events", "routine_question"):
        with tools.in_wake(kind) if kind else _no_wake(tools):
            out = await tools.propose_grant(args)
        assert out.get("is_error"), kind
    assert grants.stored(env.core) == []
    with tools.in_wake("user_message", "m_1"):
        out = await tools.propose_grant(args)
    assert not out.get("is_error"), out
    [g] = grants.stored(env.core)
    assert g.status == "proposed" and find(env) is None
    assert g.question() == "Allow Bash for Planner runs on app without asking?"
    # the operator's surface got it, with the three buttons
    await env.channel.flush()
    [msg] = env.api.sent
    assert g.question() in msg["text"]
    labels = [b["text"] for b in msg["buttons"][0]]
    assert labels == ["Grant", "Grant for 1 hour", "No"]
    # the orchestrator cannot answer it or make a grant itself
    with pytest.raises(grants.GrantError):
        grants.answer_proposal(env.core, g.id, "grant", by="orchestrator")
    with pytest.raises(grants.GrantError):
        grants.create(env.core, repo="app", roles="*", kinds="*", by="orchestrator")
    assert find(env) is None


# 031 Task 4
async def test_propose_grant_on_the_operators_message_grants_at_once(env) -> None:
    from switchboard.orchestrator import operator_ask

    tools, _ = make_tools(env)
    _, q, pending = await _permission(env, "a", "Bash", {"command": "ls && pwd"})
    text = "stop asking me about Bash on app"
    msg = env.core.record_message("user_to_orch", "telegram", text)
    args = {
        "scope": {"repo": "app", "roles": ["manual"], "kinds": ["bash"]},
        "reason": "the user asked",
    }
    for bad in ("no", "forever", 1):
        with tools.in_wake("user_message", msg.id):
            out = await tools.propose_grant({**args, "choice": bad})
        assert out.get("is_error"), bad
    assert grants.stored(env.core) == []
    with tools.in_wake("user_message", msg.id):
        out = await tools.propose_grant(args)  # choice: hour by default
    assert not out.get("is_error"), out
    [g] = grants.stored(env.core)
    assert (g.status, g.created_by) == ("active", "operator_ask")
    assert g.expires_at == grants.iso(env.clock_.now + timedelta(hours=1))
    # the waiting question it covers is answered, as the operator's tap does
    assert await asyncio.wait_for(pending, 1) == {"allow": True}
    assert env.core.get_question(q.id).answered_by == "grant"
    [row] = [
        e for e in env.core.events_for("orchestrator", "orchestrator")
        if e["kind"] == operator_ask.ACTED
    ]  # fmt: skip
    assert row["action"] == "grant" and row["message_text"] == text
    assert row["detail"]["grant_id"] == g.id and row["detail"]["choice"] == "hour"
    # no proposal notice: nothing waits for a tap
    await env.channel.flush()
    assert not any("proposed" in m["text"] for m in env.api.sent)
    # choice grant: no expiry
    with tools.in_wake("user_message", msg.id):
        out = await tools.propose_grant({**args, "choice": "grant"})
    made = json.loads(out["content"][0]["text"])
    assert made["status"] == "active" and made["expires_at"] is None
    assert grants.get(env.core, made["proposal_id"]).expires_at is None


# end 031 Task 4


class _no_wake:
    def __init__(self, tools):
        self.tools = tools

    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def _tap(grant_id: str, action: str, *, chat: int = CHAT, uid: int = 1) -> dict:
    return {
        "update_id": uid,
        "callback_query": {
            "id": f"cb{uid}",
            "from": {"id": chat},
            "data": f"g:{grant_id}:{action}",
            "message": {"message_id": 100, "chat": {"id": chat, "type": "private"}},
        },
    }


async def test_proposal_taps(env) -> None:
    hour = grants.propose(env.core, repo="app", roles="*", kinds=["bash"], reason="")
    no = grants.propose(env.core, repo="app", roles="*", kinds=["read"], reason="")
    # a foreign chat's tap does nothing
    await env.channel.handle_update(_tap(hour.id, "hour", chat=999))
    assert grants.get(env.core, hour.id).status == "proposed"
    await env.channel.handle_update(_tap(hour.id, "hour", uid=2))
    g = grants.get(env.core, hour.id)
    assert g.status == "active"
    assert g.expires_at == grants.iso(env.clock_.now + timedelta(hours=1))
    await env.channel.handle_update(_tap(hour.id, "grant", uid=3))  # second tap
    assert grants.get(env.core, hour.id).expires_at == g.expires_at
    assert "already active" in env.api.acks[-1][1]
    await env.channel.handle_update(_tap(no.id, "no", uid=4))
    assert grants.get(env.core, no.id).status == "declined"
    assert find(env, kind="read") is None and find(env) == hour.id


# --- 6: pending questions -----------------------------------------------------------


async def _permission(env, title: str, tool: str, tool_input: dict, runtime="claude"):
    task = env.core.create_task(title, "app", runtime=runtime)
    run = await env.manager.start_task(task.id)
    pending = env.fake.ask(run.id, "permission", {"tool": tool, "input": tool_input})
    await asyncio.sleep(0)
    return run, env.core.pending_question_for(run.id), pending


async def test_a_new_grant_answers_the_questions_already_waiting(env) -> None:
    run, q, pending = await _permission(env, "a", "Bash", {"command": "ls && pwd"})
    _, skill_q, skill = await _permission(env, "b", "Skill", {"skill": "x"})
    _, out_q, outside = await _permission(env, "c", "Edit", {"file_path": "/etc/x"})
    assert await env.manager.apply_grants() == []  # no grant yet
    g = grants.create(env.core, repo="app", roles=["builder"], kinds="*", by="test")
    assert await env.manager.apply_grants() == []  # these are manual runs
    grants.revoke(env.core, g.id, by="test")
    g = grants.create(env.core, repo="app", roles=["manual"], kinds="*", by="test")
    assert await env.manager.apply_grants() == [q.id]
    assert await asyncio.wait_for(pending, 1) == {"allow": True}
    stored = env.core.get_question(q.id)
    assert (stored.answered_by, stored.answered_via) == ("grant", "grant")
    [audit] = [
        e for e in env.core.events_for("run", run.id)
        if e["kind"] == "permission.auto_allowed"
    ]  # fmt: skip
    assert audit["grant_id"] == g.id and audit["tool"] == "Bash"
    assert audit["summary"] == "Bash: ls && pwd"
    # never covered: still waiting for the operator
    for other in (skill_q, out_q):
        assert env.core.get_question(other.id).status == "pending"
    assert not skill.done() and not outside.done()


async def test_a_codex_runs_question_is_never_answered(env) -> None:
    env.manager.runtimes["codex"] = env.fake
    env.manager.config.accounts.append(
        env.manager.config.accounts[0].model_copy(
            update={"alias": "codex-a", "provider": "codex"}
        )
    )
    from switchboard.core import capacity

    capacity.sync_accounts(env.core, env.manager.config.accounts)
    _, q, pending = await _permission(
        env, "x", "Bash", {"command": "ls"}, runtime="codex"
    )
    assert env.core.get_run(q.run_id).runtime == "codex"
    grants.create(env.core, repo="*", roles="*", kinds="*", by="test")
    assert await env.manager.apply_grants() == []
    assert not pending.done()


# --- 8: API, Telegram /grants, CLI ------------------------------------------------


def test_api_grants(env) -> None:
    app = FastAPI()
    app.include_router(api_router(env.manager), prefix="/api")
    client = TestClient(app)
    assert client.get("/api/grants").status_code == 403  # the existing auth
    r = client.post("/api/grants", headers=H, json={
        "repo": "app", "roles": ["planner"], "kinds": ["bash"],
    })  # fmt: skip
    assert r.status_code == 201, r.text
    gid = r.json()["grant"]["id"]
    bad = client.post("/api/grants", headers=H, json={
        "repo": "nope", "roles": ["*"], "kinds": ["*"],
    })  # fmt: skip
    assert bad.status_code == 422
    listed = client.get("/api/grants", headers=H).json()
    assert [g["id"] for g in listed["active"]] == [gid]
    assert listed["active"][0]["text"] == "Bash for Planner runs on app"
    assert client.delete(f"/api/grants/{gid}", headers=H).status_code == 200
    assert client.delete(f"/api/grants/{gid}", headers=H).status_code == 409
    assert client.get("/api/grants", headers=H).json()["active"] == []
    p = grants.propose(env.core, repo="app", roles="*", kinds="*", reason="r")
    r = client.post(f"/api/grants/{p.id}/answer", headers=H, json={"choice": "hour"})
    assert r.status_code == 200 and r.json()["grant"]["expires_at"]


async def test_telegram_grants_lists_with_revoke_buttons(env) -> None:
    env.manager.config.repos[0].yolo = True
    g = grants.create(env.core, repo="app", roles=["planner"], kinds=["bash"],
                      by="test")  # fmt: skip
    msg = {"message_id": 5, "chat": {"id": CHAT, "type": "private"},
           "from": {"id": CHAT}, "text": "/grants"}  # fmt: skip
    await env.channel.handle_update({"update_id": 1, "message": msg})
    await env.channel.flush()
    [sent] = env.api.sent
    assert "yolo: false" in sent["text"] and g.describe() in sent["text"]
    [[revoke]] = sent["buttons"]
    assert revoke["callback_data"] == f"g:{g.id}:revoke"
    await env.channel.handle_update(_tap(g.id, "revoke", uid=2))
    assert grants.get(env.core, g.id).status == "revoked"


def test_cli_grants(config, tmp_path, monkeypatch, capsys) -> None:
    from switchboard import grants_cli

    db = tmp_path / "state" / "sb.db"
    db.parent.mkdir()
    Core(connect(db)).conn.close()
    config.settings.db_path = db
    monkeypatch.setattr(grants_cli, "_core", lambda cfg: Core(connect(db)))
    import switchboard.cli as cli_mod

    monkeypatch.setattr(cli_mod, "load_config", lambda path: config)
    c = ["--config", str(tmp_path)]
    assert main(["grants", "add", "--repo", "app", "--roles", "planner,reviewer",
                 "--kinds", "bash", "--minutes", "60", *c]) == 0  # fmt: skip
    out = capsys.readouterr().out
    gid = out.split(":")[0]
    assert "Bash for Planner, Reviewer runs on app" in out
    assert main(["grants", "add", "--repo", "app", "--kinds", "web", *c]) == 2
    assert main(["grants", "list", *c]) == 0
    assert gid in capsys.readouterr().out
    assert main(["grants", "revoke", gid, *c]) == 0
    assert main(["grants", "revoke", gid, *c]) == 2


# Pair Task 20: yolo on by default. Failure modes: 9. a repo does not
# inherit switchboard.yaml's yolo, or cannot opt out with yolo: false; 10.
# the grant's reason hides where yolo came from; 11. the revoke refusal
# does not say how to turn it off for that repo; 12. an unknown alias is
# silently not yolo.
def test_config_grants_follow_repo_yolo_and_name_the_source(config) -> None:
    from switchboard.config import repo_yolo

    config.settings.yolo = True
    config.repos[0].yolo = None
    other = config.repos[0].model_copy(update={"alias": "web", "yolo": True})
    off = config.repos[0].model_copy(update={"alias": "lib", "yolo": False})
    config.repos += [other, off]
    assert [repo_yolo(config, a) for a in ("app", "web", "lib")] == [True, True, False]
    with pytest.raises(KeyError):
        repo_yolo(config, "nope")
    got = {g.id: g.reason for g in grants.config_grants(config)}
    assert got == {
        "yolo:app": "switchboard.yaml yolo: true (inherited)",
        "yolo:web": "repos.yaml yolo: true",
    }
    config.settings.yolo = False
    assert [g.id for g in grants.config_grants(config)] == ["yolo:web"]


def test_revoking_a_yolo_grant_says_how_to_turn_it_off(env) -> None:
    with pytest.raises(grants.GrantError) as err:
        grants.revoke(env.core, "yolo:app", by="test")
    assert "set yolo: false on app in repos.yaml" in str(err.value)


# end Pair Task 20
