"""End-to-end M3b flow: personas, modes, role capabilities and repo-native setup.

The real `build()` app runs inside `TestClient`; Core, RunManager, persona
code, repo-setup detection, the API and the orchestrator tools are production
code, and so are ClaudeRuntime (only the Claude SDK client is faked:
`FakeClient`) and CodexRuntime (talking to the scripted fake app-server
subprocess). The "agent" is the test: it calls the options' `can_use_tool` and
`PreToolUse` hook exactly as the CLI would, and answers through scripts.

The repo is platform-shaped: committed CLAUDE.md / AGENTS.md, a
`.claude/settings.json` that turns superpowers off and runs a hook from a
binary absent on this host, its own role skills, an `.agents/skills` symlink
into `.claude/skills`, a skill symlink pointing outside the repo, `.mcp.json`
and a `.codex/config.toml` MCP server. The operator plugin directory holds a
stock-shaped `superpowers` (it ships `hooks/`, so it is rejected).

Failure modes this flow exposes:
1. a persona edit changes a run that already started, or a restart makes the
   resumed run use the edited text (Review Focus 4);
2. a read-only role writes outside .switchboard/ through Edit/Write, a path
   through `..` or a symlink, a Bash command, or a Codex file-change approval,
   or a repo permission rule lets it (Review Focus 3);
3. the repo's disabled plugin is loaded anyway, or the repo's own role skill
   is not the one the run is told to use (Review Focus 1);
4. a repo hook with a missing binary, a skill symlink out of the repo, or a
   rejected operator plugin stops the run from starting (Review Focus 2);
5. an archived persona can still be picked for a new task, or breaks a task
   that already named it (Review Focus 4);
6. the effective setup shown to the operator differs from what the runtime
   got; repo MCP servers stay on for either runtime;
7. hostile persona input or a name clash (case, NFKC) is written (Review
   Focus 5, over HTTP).
"""

import asyncio
import json
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from claude_agent_sdk import SystemMessage, ToolPermissionContext
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.config import AccountConfig, Config
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.env import codex_env
from switchboard.runtimes.tool_profiles import CODEX_FEATURES_OFF  # M4S final fix A
from tests.e2e.test_m1_flow import H, Transcript, git
from tests.fakes.fake_codex import FakeCodex
from tests.test_claude_runtime import FakeClient
from tests.test_plugins import make_plugin
from tests.test_worktrees import _ENV, make_repo

ARTIFACT = Path(__file__).parent / "artifacts" / "m3b_flow.e2e.json"
CTX = ToolPermissionContext(tool_use_id="t")
COMMIT = ("-c", "user.email=t@t", "-c", "user.name=t")
# NFKC folds it to "F": a name clash with "Fast Builder".
FULLWIDTH_F = chr(0xFF26)
DEAD_HOOK = "/Users/someone/.local/bin/graphify hook-guard search"


def platform_repo(path: Path, outside: Path) -> None:
    make_repo(path)

    def write(rel: str, text: str) -> None:
        target = path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    write("CLAUDE.md", "Platform rules.\n")
    write("AGENTS.md", "See CLAUDE.md.\n")
    settings = {
        "enabledPlugins": {"superpowers@claude-plugins-official": False},
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Bash|Grep",
                    "hooks": [{"type": "command", "command": DEAD_HOOK}],
                }
            ]
        },
    }
    write(".claude/settings.json", json.dumps(settings))
    for name in ("platform-spec", "platform-review"):
        write(
            f".claude/skills/{name}/SKILL.md",
            f"---\nname: {name}\ndescription: x\n---\n",
        )
    (path / ".agents" / "skills").mkdir(parents=True)
    (path / ".agents" / "skills" / "platform-review").symlink_to(
        "../../.claude/skills/platform-review"
    )
    # A skill that lives outside the repo: never listed, never followed.
    (outside / "SKILL.md").parent.mkdir(parents=True)
    (outside / "SKILL.md").write_text("---\nname: escape\n---\n")
    (path / ".claude" / "skills" / "escape").symlink_to(outside)
    mcp = {"mcpServers": {"linear": {"type": "http", "url": "https://x"}}}
    write(".mcp.json", json.dumps(mcp))
    write(".codex/config.toml", '[mcp_servers.linear]\nurl = "https://x"\n')
    write("src/a.py", "x = 1\n")
    git("add", "-A", cwd=path)
    git(*COMMIT, "commit", "-m", "platform setup", cwd=path)


def stock_superpowers(plugin_dir: Path) -> None:
    """The stock plugin as shipped: it carries hooks/, so it is rejected."""
    path = make_plugin(plugin_dir)
    (path / "hooks").mkdir()
    (path / "hooks" / "hooks.json").write_text('{"hooks": {}}')


def options_facts(o: Any) -> dict[str, Any]:
    prompt = o.system_prompt if isinstance(o.system_prompt, dict) else {}
    return {
        "system_prompt_preset": prompt.get("preset"),
        "system_prompt": prompt.get("append"),
        "effort": o.effort,
        "plugins": [p["path"] for p in o.plugins],
        "strict_mcp_config": o.strict_mcp_config,
        "skills_option": o.skills,
        "setting_sources": o.setting_sources,
        "capability_hook": bool(o.hooks),
        "resume": o.resume,
        "git_pin": sorted(k for k in o.env if k.startswith("GIT_")),
    }


def wait_for(check: Callable[[], Any], what: str, seconds: float = 30.0) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def decision(client: TestClient, opts: Any, tool: str, tool_input: dict) -> str:
    """`can_use_tool` for a call it decides itself (allow or deny; an `ask`
    would raise an operator question and block here)."""
    result = client.portal.call(opts.can_use_tool, tool, tool_input, CTX)
    if type(result).__name__ == "PermissionResultAllow":
        return "allow"
    return f"deny: {result.message}"


def hook(client: TestClient, opts: Any, tool: str, tool_input: dict) -> str:
    """The in-process PreToolUse hook as the CLI calls it: its decision beats
    the repo's own `permissions.allow` rules."""
    [matcher] = opts.hooks["PreToolUse"]
    data = {
        "tool_name": tool,
        "tool_input": tool_input,
        "hook_event_name": "PreToolUse",
    }
    out = client.portal.call(matcher.hooks[0], data, "tu", {"signal": None})
    return out.get("hookSpecificOutput", {}).get("permissionDecision", "continue")


UNTRUSTED = (
    "/repo is marked as untrusted in the effective configuration. To load "
    "project-local config, update its trust setting."
)


def review_script() -> dict[str, Any]:
    def change(item_id: str, path: str, kind: str) -> dict[str, Any]:
        item = {
            "id": item_id,
            "type": "fileChange",
            "changes": [{"path": path, "kind": {"type": kind}, "diff": ""}],
        }
        return {"notify": "item/started", "params": {"item": item}}

    def approve(item_id: str, name: str) -> dict[str, Any]:
        params = {
            "itemId": item_id,
            "threadId": "$thread",
            "turnId": "$turn",
            "startedAtMs": 1,
        }
        return {
            "request": "item/fileChange/requestApproval",
            "name": name,
            "params": params,
        }

    project = {
        "name": {"type": "project", "dotCodexFolder": "/repo/.codex"},
        "version": "v",
        "config": {"mcp_servers": {"linear": {"url": "https://x"}}},
        "disabledReason": UNTRUSTED,
    }
    message = {"id": "i_msg", "type": "agentMessage", "text": "Review written"}
    return {
        "config_read": {"config": {}, "origins": {}, "layers": [project]},
        "turns": [
            [
                change("i_src", "src/a.py", "update"),
                approve("i_src", "fc_src"),
                change("i_note", ".switchboard/review.md", "add"),
                approve("i_note", "fc_note"),
                {"notify": "item/completed", "params": {"item": message}},
                {"complete": {"status": "completed"}},
            ]
        ],
    }


def test_m3b_flow(config: Config, tmp_path: Path, monkeypatch) -> None:
    for k in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        monkeypatch.setenv(k, _ENV[k])
    repo = tmp_path / "repo"
    platform_repo(repo, tmp_path / "outside-skill")
    plugins = tmp_path / "plugins"
    stock_superpowers(plugins)
    config.settings.plugin_dir = plugins
    config.repos[0].roles = {"plan": "platform-spec", "review": "platform-review"}
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "cx")
    )
    config.settings.max_concurrent_runs = 8  # every step keeps its runs open
    for account in config.accounts:
        account.max_runs = 4
    codex = FakeCodex(tmp_path, review_script())
    tr = Transcript(tmp_path)
    FakeClient.instances.clear()

    def runtimes() -> dict[str, Any]:
        return {
            "claude": ClaudeRuntime(client_factory=FakeClient),
            "codex": CodexRuntime(
                codex.command, lambda home: {**codex_env(home), **codex.env}
            ),
        }

    def post_task(client: TestClient, **kw: Any) -> Any:
        body = {"title": "T", "repo": "app", **kw}
        return client.post("/api/tasks", headers=H, json=body)

    def run_id(client: TestClient, task_id: str) -> str:
        return client.get(f"/api/tasks/{task_id}", headers=H).json()["runs"][0]["id"]

    def run(client: TestClient, rid: str) -> dict[str, Any]:
        return client.get(f"/api/runs/{rid}", headers=H).json()

    def personas(client: TestClient) -> list[dict[str, Any]]:
        return client.get("/api/personas", headers=H).json()

    def setup_facts(detail: dict[str, Any]) -> dict[str, Any]:
        keys = (
            "mapped_skill",
            "mapped_skill_found",
            "listed_skills",
            "plugins",
            "plugins_dropped",
            "allow_mcp",
            "disable_mcp",
            "warnings",
        )
        return {k: detail["setup"][k] for k in keys}

    # ---------------- first daemon ----------------
    app, manager = build(config, runtimes=runtimes())
    core = manager.core
    with TestClient(app) as client:
        # 1. presets; the stock superpowers is rejected but nothing breaks
        listed = personas(client)
        plugin_scan = client.get("/api/plugins", headers=H).json()
        keys = ("name", "role", "runtime", "capability", "available", "warnings")
        tr.add(
            "1 presets are seeded",
            personas=[{k: p[k] for k in keys} for p in listed],
            plugins=plugin_scan,
        )
        names = [p["name"] for p in listed]
        assert names == [
            "Planner", "Builder", "Reviewer", "Stack Reviewer",
            "Helper Reviewer", "Helper Researcher",  # P2c Task 3
            "Scout",  # P5a Task 5
            "Pair Author", "Pair Reviewer",  # Pair Task 8
            "Jam",  # 047 Task 2
            "Diagrammer",  # 087 T1
        ]  # fmt: skip
        assert all(p["available"] for p in listed)  # a codex runtime is registered
        assert plugin_scan[0]["name"] == "superpowers"
        assert plugin_scan[0]["usable"] is False

        # 2. CRUD over HTTP: hostile input is refused with no partial write
        fast = {
            "name": "Fast Builder",
            "role": "build",
            "runtime": "claude",
            "capability": "build",
            "instructions": "You are the Fast Builder.",
            "effort": "low",
        }
        created = client.post("/api/personas", headers=H, json=fast)
        hostile = client.post(
            "/api/personas", headers=H, json={**fast, "name": "X", "skills": ["all"]}
        )
        clash_case = client.post(
            "/api/personas", headers=H, json={**fast, "name": " fast builder "}
        )
        clash_nfkc = client.post(
            "/api/personas",
            headers=H,
            json={**fast, "name": FULLWIDTH_F + "ast Builder"},
        )
        planner_id = next(p["id"] for p in listed if p["name"] == "Planner")
        patched = client.patch(
            f"/api/personas/{planner_id}", headers=H, json={"effort": "xhigh"}
        )
        tr.add(
            "2 persona CRUD",
            created=created.status_code,
            hostile=hostile.status_code,
            hostile_detail=hostile.json()["detail"],
            clash_case=clash_case.status_code,
            clash_nfkc=clash_nfkc.status_code,
            patched_effort=patched.json()["effort"],
            names=[p["name"] for p in personas(client)],
        )
        statuses = (
            created.status_code,
            hostile.status_code,
            clash_case.status_code,
            clash_nfkc.status_code,
        )
        assert statuses == (201, 422, 409, 409)
        assert "input" not in hostile.json()["detail"][0]  # the trimmed 422
        assert [p["name"] for p in personas(client)] == [*names, "Fast Builder"]

        # 3. plan task: Planner on Claude with the repo's own skill
        r = post_task(client, title="Plan the export", mode="plan", start=True)
        plan_task = r.json()
        rid = run_id(client, plan_task["id"])
        tr.alias(plan_task["id"], "t_plan")
        tr.alias(rid, "r_plan")
        facts = options_facts(FakeClient.instances[0].options)
        detail = run(client, rid)
        tr.add(
            "3 plan task starts as Planner with the repo's own skill",
            status=r.status_code,
            task={k: plan_task[k] for k in ("mode", "default_runtime")},
            run_status=detail["status"],
            role=detail["role"],
            options=facts,
            persona=detail["persona"]["name"],
            capability=detail["persona"]["capability"],
            setup=setup_facts(detail),
        )
        prompt = facts["system_prompt"]
        assert facts["system_prompt_preset"] == "claude_code"
        assert prompt.startswith("You are the Planner.")
        assert "`platform-spec`" in prompt and "read-only role" in prompt
        assert "superpowers" not in prompt
        assert facts["plugins"] == [] and facts["strict_mcp_config"] is True
        assert facts["skills_option"] is None
        # M4S Task 19 (deliberate change; was ["project"]): no setting source;
        # the repo's instructions arrive as fenced data from a trusted commit.
        assert facts["setting_sources"] == []
        assert facts["capability_hook"] is True and facts["git_pin"]
        dropped = detail["setup"]["plugins_dropped"]
        assert dropped == [
            {"name": "superpowers", "reason": "disabled by the repo (enabledPlugins)"}
        ]
        warnings = detail["setup"]["warnings"]
        assert any("graphify" in w for w in warnings)
        assert detail["status"] == "running"  # the dead hook did not stop it
        assert "escape" not in detail["setup"]["repo"]["claude_skills"]

        # 4. read-only enforcement through the real ClaudeRuntime
        worktree = Path(
            client.get(f"/api/tasks/{plan_task['id']}", headers=H).json()["worktree"]
        )
        (worktree / ".switchboard").mkdir(exist_ok=True)
        (worktree / ".switchboard" / "link").symlink_to("..")
        opts = FakeClient.instances[0].options
        probes = [
            ("Write", {"file_path": "src/x.py"}),
            ("Edit", {"file_path": ".switchboard/../src/a.py"}),
            ("Write", {"file_path": ".switchboard/link/src/a.py"}),
            ("Write", {"file_path": ".switchboard/plan.md"}),
            ("Bash", {"command": "git status"}),
            ("Skill", {"skill": "platform-spec"}),
            ("Read", {"file_path": "src/a.py"}),
        ]
        decisions = {
            f"{t} {next(iter(i.values()))}": decision(client, opts, t, i)
            for t, i in probes
        }
        hook_probes = [
            ("Write", {"file_path": "src/x.py"}),
            ("Write", {"file_path": ".switchboard/plan.md"}),
            ("Bash", {"command": "sed -i s/1/2/ src/a.py"}),
            ("Bash", {"command": "git commit -am x"}),
            ("Bash", {"command": "echo y > src/a.py"}),
            ("Bash", {"command": "tee src/a.py"}),
            ("Bash", {"command": "git status"}),
        ]
        hooks = {
            f"{t} {next(iter(i.values()))}": hook(client, opts, t, i)
            for t, i in hook_probes
        }

        async def ask_bash() -> tuple[asyncio.Task, Any]:
            pending = asyncio.create_task(
                opts.can_use_tool("Bash", {"command": "sed -i s/1/2/ src/a.py"}, CTX)
            )
            for _ in range(500):
                if asked := core.pending_question_for(rid):
                    return pending, asked
                await asyncio.sleep(0.01)
            raise AssertionError("no permission question")

        # Core is touched on the app's loop only (one sqlite connection).
        pending, question = client.portal.call(ask_bash)
        tr.alias(question.id, "q_sed")
        answered = client.post(
            f"/api/questions/{question.id}/answer",
            headers=H,
            json={"answer": {"allow": False}},
        )

        async def finish(task: asyncio.Task) -> Any:
            return await task

        sed_result = client.portal.call(finish, pending)
        # The agent writes its artifact (the only write the role may make).
        (worktree / ".switchboard" / "plan.md").write_text("# plan\n")
        porcelain = git("status", "--porcelain", cwd=worktree)
        tr.add(
            "4 read-only role cannot change source",
            decisions=decisions,
            hooks=hooks,
            sed_question=question.kind,
            sed_answer_status=answered.status_code,
            sed_result=type(sed_result).__name__,
            source_unchanged=(worktree / "src" / "a.py").read_text(),
            git_status=porcelain,
        )
        for denied in (
            "Write src/x.py",
            "Edit .switchboard/../src/a.py",
            "Write .switchboard/link/src/a.py",
        ):
            assert decisions[denied].startswith("deny"), denied
        for allowed in (
            "Write .switchboard/plan.md",
            "Bash git status",
            "Skill platform-spec",
            "Read src/a.py",
        ):
            assert decisions[allowed] == "allow", allowed
        assert hooks["Write src/x.py"] == "deny"
        assert hooks["Write .switchboard/plan.md"] == "continue"
        assert hooks["Bash git status"] == "continue"
        for cmd in ("sed -i s/1/2/ src/a.py", "git commit -am x"):
            assert hooks[f"Bash {cmd}"] in ("ask", "deny"), cmd
        for cmd in ("echo y > src/a.py", "tee src/a.py"):
            assert hooks[f"Bash {cmd}"] in ("ask", "deny"), cmd
        assert question.kind == "permission" and answered.status_code == 200
        assert type(sed_result).__name__ == "PermissionResultDeny"
        assert porcelain == ""  # .switchboard/ is excluded, src untouched

        # 5a. persist the session id, edit Planner, then the daemon stops
        client.portal.call(
            FakeClient.instances[0].inbox.put,
            SystemMessage(subtype="init", data={"session_id": "s-plan"}),
        )
        wait_for(lambda: run(client, rid)["session_id"] == "s-plan", "session id")
        edited = client.patch(
            f"/api/personas/{planner_id}",
            headers=H,
            json={"instructions": "You are the Planner, EDITED."},
        )
        assert edited.status_code == 200
    manager.core.conn.close()

    # ---------------- second daemon (restart, same database) ----------------
    FakeClient.instances.clear()
    app2, manager2 = build(config, runtimes=runtimes())
    with TestClient(app2) as client2:
        wait_for(lambda: FakeClient.instances, "recovery to resume the plan run")
        resumed = options_facts(FakeClient.instances[0].options)
        r2 = post_task(client2, title="Plan again", mode="plan", start=True)
        tr.alias(r2.json()["id"], "t_plan2")
        tr.alias(run_id(client2, r2.json()["id"]), "r_plan2")
        fresh = options_facts(FakeClient.instances[-1].options)
        tr.add(
            "5 a restart resumes with the snapshot, a new run gets the edit",
            resumed_run_status=run(client2, rid)["status"],
            resumed_instructions_start=resumed["system_prompt"].splitlines()[0],
            resumed_resume=resumed["resume"],
            resumed_effort=resumed["effort"],
            fresh_instructions_start=fresh["system_prompt"].splitlines()[0],
            fresh_resume=fresh["resume"],
            fresh_effort=fresh["effort"],
        )
        assert len(FakeClient.instances) == 2
        assert "EDITED" not in resumed["system_prompt"]
        assert resumed["resume"] == "s-plan" and resumed["effort"] == "xhigh"
        assert "EDITED" in fresh["system_prompt"] and fresh["effort"] == "xhigh"
        assert fresh["resume"] is None

        # 6. review task: Reviewer on Codex, read-only
        r3 = post_task(client2, title="Review it", mode="review", start=True)
        review_task = r3.json()
        review_rid = run_id(client2, review_task["id"])
        tr.alias(review_task["id"], "t_review")
        tr.alias(review_rid, "r_review")
        wait_for(
            lambda: run(client2, review_rid)["status"] == "idle", "the review turn"
        )
        [thread] = codex.received("thread/start")
        [turn] = codex.received("turn/start")
        replies = {
            r["reply"]: r["message"]["result"]["decision"]
            for r in codex.records()
            if r.get("reply") in ("fc_src", "fc_note")
        }
        activity = client2.get(f"/api/runs/{review_rid}/activity", headers=H).json()[
            "events"
        ]
        texts = [e["data"].get("text", "") for e in activity]
        notes = [t for t in texts if t.startswith("[switchboard]")]
        review_detail = run(client2, review_rid)
        inbox = client2.get("/api/inbox", headers=H).json()["questions"]
        thread_config = thread.get("config") or {}
        env_policy = thread_config.get("shell_environment_policy", {})
        tr.add(
            "6 review runs on codex, read-only",
            status=r3.status_code,
            runtime=review_detail["runtime"],
            persona=review_detail["persona"]["name"],
            capability=review_detail["persona"]["capability"],
            thread_sandbox=thread["sandbox"],
            turn_sandbox=turn["sandboxPolicy"],
            thread_mcp_servers=thread_config.get("mcp_servers"),
            thread_features=thread_config.get("features"),
            thread_env_policy_keys=sorted(env_policy),
            thread_env_pin=sorted(env_policy.get("set", {})),
            instructions_start=thread["developerInstructions"].splitlines()[0],
            setup=setup_facts(review_detail),
            approvals=replies,
            questions_raised=[q["kind"] for q in inbox],
            run_notes=notes,
            run_status=review_detail["status"],
        )
        assert replies == {"fc_src": "decline", "fc_note": "accept"}
        assert thread["sandbox"] == "read-only"
        assert turn["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}
        assert thread_config["mcp_servers"] == {
            "linear": {"url": "https://x", "enabled": False}
        }
        # M4S final fix A (deliberate change; was the skill switch only).
        assert thread_config["features"] == CODEX_FEATURES_OFF
        assert env_policy["set"] and set(env_policy) == {"set"}
        dev = thread["developerInstructions"]
        assert dev.startswith("You are the Reviewer.") and "`platform-review`" in dev
        assert review_detail["setup"]["mapped_skill_found"] is True
        assert inbox == []  # the source edit was never asked
        # M4S Task 19 (deliberate change; was: a "did not load this
        # repository's AGENTS.md" note): every thread is untrusted by design.
        assert not any("did not load" in n for n in notes)
        assert thread_config["project_doc_max_bytes"] == 0
        assert all(
            v == {"trust_level": "untrusted"}
            for v in thread_config["projects"].values()
        )
        assert any("turned off" in n and '"linear"' in n for n in notes)
        assert any("outside .switchboard/" in n for n in notes)

        # 7. archive Builder
        builder_id = next(p["id"] for p in personas(client2) if p["name"] == "Builder")
        draft = post_task(client2, title="Named builder", persona_id=builder_id)
        draft = draft.json()
        tr.alias(draft["id"], "t_named")
        archived = client2.patch(
            f"/api/personas/{builder_id}", headers=H, json={"archived": True}
        )
        refused = post_task(client2, title="Again", persona_id=builder_id)
        queued = client2.post(f"/api/tasks/{draft['id']}/queue", headers=H)
        named_rid = run_id(client2, draft["id"])
        tr.alias(named_rid, "r_named")
        named_detail = run(client2, named_rid)
        defaulted = post_task(client2, title="Default builder").json()
        tr.alias(defaulted["id"], "t_default")
        everyone = client2.get(
            "/api/personas", headers=H, params={"include_archived": True}
        ).json()
        by_id = {p["id"]: p["name"] for p in everyone}
        tr.add(
            "7 archived personas",
            archived=archived.json()["archived"],
            listed=[p["name"] for p in personas(client2)],
            refused=refused.status_code,
            refused_detail=refused.json()["detail"],
            named_task_status=queued.json()["status"],
            named_run_status=named_detail["status"],
            named_run_persona=named_detail["persona"]["name"],
            named_run_plugins=named_detail["setup"]["plugins"],
            named_run_plugins_dropped=named_detail["setup"]["plugins_dropped"],
            default_after_archive=by_id[defaulted["persona_id"]],
        )
        assert refused.status_code == 422 and "archived" in refused.json()["detail"]
        assert queued.json()["status"] == "active"
        assert named_detail["status"] == "running"
        assert named_detail["persona"]["name"] == "Builder"
        assert named_detail["setup"]["plugins"] == []
        # The repo's own switch wins over the host's check (stock hooks/).
        assert named_detail["setup"]["plugins_dropped"] == dropped
        assert by_id[defaulted["persona_id"]] == "Fast Builder"

        # 8. orchestrator tool
        async def send(text: str) -> None:
            pass

        tools = OrchestratorTools(manager2, send)
        ok = client2.portal.call(
            tools.create_task,
            {
                "title": "Orch plan",
                "body": "",
                "repo": "app",
                "mode": "plan",
                "persona": " planner ",
            },
        )
        bad = client2.portal.call(
            tools.create_task,
            {"title": "Orch bad", "body": "", "repo": "app", "persona": "Wizard"},
        )
        archived_by_name = client2.portal.call(
            tools.create_task,
            {"title": "Orch arch", "body": "", "repo": "app", "persona": "Builder"},
        )
        ok_payload = json.loads(ok["content"][0]["text"])
        tr.add(
            "8 orchestrator create_task",
            ok=ok_payload | {"task_id": "<id>"},
            ok_is_error=bool(ok.get("is_error")),
            bad_is_error=bad.get("is_error"),
            bad_text=bad["content"][0]["text"],
            archived_is_error=archived_by_name.get("is_error"),
            archived_text=archived_by_name["content"][0]["text"],
        )
        assert not ok.get("is_error") and ok_payload["persona"] == "Planner"
        assert ok_payload["mode"] == "plan"
        assert bad["is_error"] is True and "Planner" in bad["content"][0]["text"]
        assert archived_by_name["is_error"] is True

        # 9. repo setup report
        report = client2.get("/api/repos/app/setup", headers=H).json()
        setup = report["setup"]
        hook_keys = ("source", "event", "matcher", "binary", "exists")
        tr.add(
            "9 repo setup report",
            roles=report["roles"],
            allow_mcp=report["allow_mcp"],
            claude_md=setup["claude_md"],
            agents_md=setup["agents_md"],
            claude_skills=setup["claude_skills"],
            agents_skills=setup["agents_skills"],
            hooks=[{k: h[k] for k in hook_keys} for h in setup["hooks"]],
            mcp_claude=setup["mcp_claude"],
            mcp_codex=setup["mcp_codex"],
            enabled_plugins=setup["enabled_plugins"],
            problems=setup["problems"],
        )
        assert setup["hooks"][0]["exists"] is False
        assert setup["claude_skills"] == ["platform-review", "platform-spec"]
        assert setup["agents_skills"] == ["platform-review"]
        assert setup["mcp_claude"] == ["linear"] == setup["mcp_codex"]

        # The Codex child and the Claude sessions end with their runs.
        for task in client2.get("/api/tasks", headers=H).json():
            for r in client2.get(f"/api/tasks/{task['id']}", headers=H).json()["runs"]:
                client2.post(f"/api/runs/{r['id']}/stop", headers=H)
    manager2.core.conn.close()

    rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
    if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
        ARTIFACT.write_text(rendered)
    assert rendered == ARTIFACT.read_text()
