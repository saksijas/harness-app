# switchboard/tests/test_policy_yolo.py
"""Per-repo yolo mode (`repos.yaml` `yolo: true`, the config-level grant
(repo, *, *)) and grants as `policy.decide` applies them: a Claude run's
asked call that a grant covers is allowed without a question, while every
protection outside the agent's own sandbox stays.

Failure modes written down before the code:
1. a grant allows a chained command only up to the first `&&` (a prefix
   check), so the operator is still asked for `uv run pytest && ruff check .`;
2. a grant leaks past its kinds: an Edit or Write outside the worktree, or
   into a protected dir (`.claude`, `.git`) inside it, a Read outside the
   worktree, runs unasked;
3. a grant turns a deny into an allow: WebFetch/WebSearch, a read-only
   role's edit of source;
4. a grant answers the `Skill` check, so a skill changed in the worktree
   (the M4R hook-guard bypass) loads its hooks unasked;
5. AskUserQuestion stops reaching the operator;
6. a command that would run OUTSIDE the Bash sandbox runs unasked: one of
   `sandbox.excluded_commands` (also hidden in a chain, behind a path or
   quotes), a `dangerouslyDisableSandbox` call, or any command while the
   sandbox is off;
7. a read-only run whose git could not be pinned runs `git` unasked;
8. no grants changes anything (test_policy*.py, test_claude_*.py stay green);
9. the PreToolUse hook starts allowing (it must stay strict: its `ask`
   reaches `can_use_tool`, which applies the grants), or `can_use_tool`
   ignores them;
10. a granted call leaves no trace: no `permission.auto_allowed` audit;
11. Codex treats yolo as "accept every approval": a Codex approval is a run
    OUTSIDE its sandbox, so it must still ask;
12. the orchestrator's policy picks grants up;
13. RunManager answers grant lookups for a Codex run, or forgets the yolo
    repo for a Claude one;
14. the config key is missing, defaults to on, or the example lacks the
    SECURITY note.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import yaml
from claude_agent_sdk import (
    PermissionResultAllow,
    PermissionResultDeny,
    ToolPermissionContext,
)

from switchboard.config import RepoConfig, SandboxConfig
from switchboard.core import hook_guard
from switchboard.orchestrator.policy import orchestrator_allows
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.policy import (
    GRANT_ALLOWED,
    decide,
    excluded_programs,
    request_kind,
)
from tests.test_claude_capability import make_task, run_hook
from tests.test_claude_runtime import FakeClient, Recorder, spec
from tests.test_codex_runtime import make as make_codex
from tests.test_codex_runtime import settle

CMDS = ("uv run pytest",)
CHAINED = "uv run pytest -q && ruff check . | tee out.txt; echo $HOME"
NONE = frozenset()  # sandbox on, nothing excluded
YOLO = "yolo:app"


def everything(kind: str) -> str:
    return YOLO  # the config-level grant (app, *, *)


def yolo(tool: str, tool_input: dict, cwd: Path, capability: str = "build", **kw):
    kw.setdefault("unsandboxed", NONE)
    kw.setdefault("granted", everything)
    return decide(tool, tool_input, cwd, CMDS, capability, **kw)


# --- decide ------------------------------------------------------------------


@pytest.mark.parametrize("capability", ["build", "read_only"])
def test_yolo_allows_any_bash_command_chained_and_home_paths(
    tmp_path, capability
) -> None:
    for command in (
        CHAINED,
        "cat ~/.zshrc && ls ~/src",
        "npm install && npm test",
        "sed -i s/a/b/ src/a.py",
        "git commit -am wip",
    ):
        d = yolo("Bash", {"command": command}, tmp_path, capability)
        assert (d.kind, d.reason) == ("allow", GRANT_ALLOWED + YOLO), command
    for tool in ("BashOutput", "KillShell"):
        assert yolo(tool, {"bash_id": "b1"}, tmp_path, capability).kind == "allow"


def test_yolo_edits_and_reads_inside_the_worktree_are_allowed(tmp_path) -> None:
    for tool in ("Edit", "Write", "MultiEdit"):
        assert yolo(tool, {"file_path": "src/a.py"}, tmp_path).kind == "allow"
    assert yolo("Read", {"file_path": "src/a.py"}, tmp_path).kind == "allow"
    assert yolo("Grep", {"pattern": "x"}, tmp_path).kind == "allow"
    # reading the worktree's own .git is a read inside it (asked without one)
    d = yolo("Read", {"file_path": ".git/HEAD"}, tmp_path)
    assert (d.kind, d.reason) == ("allow", GRANT_ALLOWED + YOLO)


def test_yolo_still_asks_for_edits_outside_the_worktree(tmp_path) -> None:
    for path in ("/etc/hosts", "../other/x.py", "~/.zshrc", ".claude/settings.json",
                 ".git/config", ".GIT/hooks/pre-commit"):  # fmt: skip
        for tool in ("Edit", "Write"):
            assert yolo(tool, {"file_path": path}, tmp_path).kind == "ask", path
    # reads outside the worktree are not sandboxed (the CLI's own tool)
    assert yolo("Read", {"file_path": "~/.ssh/id_ed25519"}, tmp_path).kind == "ask"
    assert yolo("Read", {"file_path": "/etc/passwd"}, tmp_path).kind == "ask"
    assert yolo("Glob", {"pattern": "/etc/*"}, tmp_path).kind == "ask"


def test_yolo_never_turns_a_deny_into_an_allow(tmp_path) -> None:
    for tool in ("WebFetch", "WebSearch"):
        d = yolo(tool, {"url": "https://example.com", "query": "x"}, tmp_path)
        assert d.kind == "deny"
    d = yolo("Edit", {"file_path": "src/a.py"}, tmp_path, "read_only")
    assert d.kind == "deny" and ".switchboard" in d.reason


def test_other_tools_are_their_own_kind(tmp_path) -> None:
    assert request_kind("mcp__db__query", {}, tmp_path, unsandboxed=NONE) == (
        "other_tool"
    )
    only_bash = {"bash": "g1"}.get
    assert yolo("mcp__db__query", {}, tmp_path, granted=only_bash).kind == "ask"
    assert yolo("mcp__db__query", {}, tmp_path).kind == "allow"


def test_yolo_still_asks_for_a_skill_when_the_worktree_skills_changed(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(hook_guard, "dirs_differ", lambda cwd: True)
    d = yolo("Skill", {"skill": "deploy"}, tmp_path)
    assert d.kind == "ask" and "skills" in d.reason
    monkeypatch.setattr(hook_guard, "dirs_differ", lambda cwd: None)
    assert yolo("Skill", {"skill": "deploy"}, tmp_path).kind == "allow"
    assert yolo("Skill", {"skill": "../x"}, tmp_path).kind == "ask"


def test_yolo_keeps_ask_user_question_routed(tmp_path) -> None:
    d = yolo("AskUserQuestion", {"questions": []}, tmp_path)
    assert (d.kind, d.reason) == ("allow", "")  # the runtime asks the operator
    assert request_kind("AskUserQuestion", {}, tmp_path, unsandboxed=NONE) is None


@pytest.mark.parametrize(
    "command",
    [
        "docker run x",
        "uv run pytest && docker build .",
        "/usr/local/bin/docker ps",
        'd"ocker" ps',
        "make && kubectl apply -f k.yaml",
    ],
)
def test_yolo_asks_for_commands_that_leave_the_sandbox(tmp_path, command) -> None:
    out = excluded_programs(["docker", "kubectl:*"])
    assert out == frozenset({"docker", "kubectl"})
    d = yolo("Bash", {"command": command}, tmp_path, unsandboxed=out)
    assert d.kind == "ask" and "sandbox" in d.reason


def test_yolo_asks_without_a_sandbox_or_with_an_escape_flag(tmp_path) -> None:
    d = yolo("Bash", {"command": "ls"}, tmp_path, unsandboxed=None)
    assert d.kind == "ask" and "sandbox" in d.reason
    escape = {"command": "ls", "dangerouslyDisableSandbox": True}
    assert yolo("Bash", escape, tmp_path).kind == "ask"
    assert yolo("Bash", {"command": "  "}, tmp_path).kind == "ask"
    assert yolo("Bash", {"command": 5}, tmp_path).kind == "ask"


def test_yolo_read_only_without_a_git_pin_still_asks_for_git(tmp_path) -> None:
    d = yolo("Bash", {"command": "ls && git log"}, tmp_path, "read_only",
             allow_git=False)  # fmt: skip
    assert d.kind == "ask"
    d = yolo("Bash", {"command": "ls -la"}, tmp_path, "read_only", allow_git=False)
    assert d.kind == "allow"


def test_without_grants_nothing_changes(tmp_path) -> None:
    for capability in ("build", "read_only"):
        d = decide("Bash", {"command": CHAINED}, tmp_path, CMDS, capability)
        assert d.kind == "ask"
        d = decide("Bash", {"command": CHAINED}, tmp_path, CMDS, capability,
                   granted=lambda kind: None, unsandboxed=NONE)  # fmt: skip
        assert d.kind == "ask"
    assert decide("Bash", {"command": "uv run pytest"}, tmp_path, CMDS).reason == ""


# --- the Claude runtime ------------------------------------------------------


class GrantRecorder(Recorder):
    """RunManager's grant callbacks: app's yolo grant covers every kind."""

    def __init__(self, grant: str | None = YOLO):
        super().__init__()
        self.grant = grant
        self.lookups: list[tuple[str, str]] = []

    def permission_grant(self, run_id, kind):
        self.lookups.append((run_id, kind))
        return self.grant

    async def permission_auto_allowed(self, run_id, grant_id, tool, tool_input):
        self.events.append(("audit", grant_id, tool, tool_input))


async def open_yolo(tmp_path: Path, capability: str = "build"):
    FakeClient.instances.clear()
    git_dir, wt = make_task(tmp_path)
    (wt / ".claude").mkdir(exist_ok=True)
    (wt / ".claude" / "settings.json").write_text(json.dumps({}))
    rt = ClaudeRuntime(
        client_factory=FakeClient,
        sandbox=SandboxConfig(excluded_commands=["docker"]),
    )
    rt.callbacks = GrantRecorder()
    s = replace(spec(wt), capability=capability, git_dir=git_dir)
    await rt.start(s, "go")
    return rt, FakeClient.instances[0], s


CTX = ToolPermissionContext(tool_use_id="tu_1", title="Run it")


async def test_claude_yolo_run_allows_a_chain_without_a_question(tmp_path) -> None:
    rt, client, s = await open_yolo(tmp_path)
    ok = await client.options.can_use_tool("Bash", {"command": CHAINED}, CTX)
    assert isinstance(ok, PermissionResultAllow)
    events = rt.callbacks.events
    assert not [e for e in events if e[0] == "question"]
    [audit] = [e for e in events if e[0] == "audit"]
    assert audit == ("audit", YOLO, "Bash", {"command": CHAINED})
    assert rt.callbacks.lookups == [(s.run_id, "bash")]
    # an auto-allowed command needs no grant: no lookup, no audit
    await client.options.can_use_tool("Bash", {"command": "uv run pytest"}, CTX)
    assert len([e for e in rt.callbacks.events if e[0] == "audit"]) == 1
    # the hook stays strict: its `ask` sends the call to can_use_tool
    out = await run_hook(client, "Bash", {"command": CHAINED})
    assert out["hookSpecificOutput"]["permissionDecision"] == "ask"
    await rt.close(s.run_id)


async def test_claude_yolo_run_still_asks_and_denies(tmp_path, monkeypatch) -> None:
    rt, client, s = await open_yolo(tmp_path)
    rt.callbacks.answer = {"allow": False}
    no = await client.options.can_use_tool("Edit", {"file_path": "/etc/x"}, CTX)
    assert isinstance(no, PermissionResultDeny)
    no = await client.options.can_use_tool("Bash", {"command": "docker ps"}, CTX)
    assert isinstance(no, PermissionResultDeny)
    web = await client.options.can_use_tool("WebFetch", {"url": "https://x"}, CTX)
    assert isinstance(web, PermissionResultDeny)
    monkeypatch.setattr(hook_guard, "dirs_differ", lambda cwd: True)
    await client.options.can_use_tool("Skill", {"skill": "deploy"}, CTX)
    asked = [e for e in rt.callbacks.events if e[0] == "question"]
    assert [e[2]["tool"] for e in asked] == ["Edit", "Bash", "Skill"]
    out = await run_hook(client, "WebSearch", {"query": "x"})
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    rt.callbacks.answer = {"answers": {"q": "a"}}
    ans = await client.options.can_use_tool(
        "AskUserQuestion", {"questions": [{"question": "q"}]}, CTX
    )
    assert isinstance(ans, PermissionResultAllow)
    assert rt.callbacks.events[-1][:2] == ("question", "decision")
    assert not [e for e in rt.callbacks.events if e[0] == "audit"]
    await rt.close(s.run_id)


async def test_claude_without_a_sandbox_no_grant_covers_bash(tmp_path) -> None:
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)  # no sandbox configured
    rt.callbacks = GrantRecorder()
    await rt.start(spec(tmp_path), "go")
    client = FakeClient.instances[0]
    rt.callbacks.answer = {"allow": False}
    await client.options.can_use_tool("Bash", {"command": "ls && pwd"}, CTX)
    assert [e[0] for e in rt.callbacks.events] == ["question"]
    await rt.close("r_1")


async def test_a_failing_grant_lookup_asks(tmp_path) -> None:
    rt, client, s = await open_yolo(tmp_path)

    def broken(run_id, kind):
        raise RuntimeError("db gone")

    rt.callbacks.permission_grant = broken
    rt.callbacks.answer = {"allow": False}
    await client.options.can_use_tool("Bash", {"command": CHAINED}, CTX)
    assert [e[0] for e in rt.callbacks.events] == ["question"]
    await rt.close(s.run_id)


# --- Codex, the orchestrator, RunManager, config ------------------------------


@pytest.mark.parametrize("on", [False, True])
async def test_codex_still_asks_in_both_modes(tmp_path, on) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "ap",
                    "params": {"itemId": "c1", "command": "ls && pwd"},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, s = make_codex(tmp_path, script)
    if on:  # callbacks that would grant everything: Codex never asks them
        cb.permission_grant = lambda run_id, kind: YOLO
    cb.answers = [{"allow": False}]
    await rt.start(s, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    [(_, kind, body)] = cb.kinds("question")
    assert kind == "permission" and body["input"]["command"] == "ls && pwd"
    reply = next(r for r in fake.records() if r.get("reply") == "ap")
    assert reply["message"]["result"]["decision"] == "decline"


def test_the_orchestrator_policy_never_runs_bash(tmp_path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    assert not orchestrator_allows("Bash", {"command": "ls"}, [repo])
    assert not orchestrator_allows("Edit", {"file_path": str(repo / "a")}, [repo])


async def test_run_manager_grants_claude_runs_only(harness) -> None:
    m = harness.manager
    task = harness.core.create_task("t", "app", runtime="claude")
    run = await m.start_task(task.id)
    assert run is not None
    assert m.permission_grant(run.id, "bash") is None  # off by default
    m.config.repos[0].yolo = True
    assert m.permission_grant(run.id, "bash") == "yolo:app"
    assert m.grant_role(harness.core.get_run(run.id)) == "manual"
    # a Codex run of the same repo never gets one (an approval leaves its sandbox)
    harness.core.conn.execute(
        "UPDATE runs SET runtime = 'codex' WHERE id = ?", (run.id,)
    )
    assert m.permission_grant(run.id, "bash") is None
    m.config.repos[0].yolo = False


def test_repo_config_yolo_defaults_off_and_is_documented() -> None:
    # Pair Task 20: a repo inherits switchboard.yaml's yolo (None), on by default
    assert RepoConfig(alias="a", path=Path("/r")).yolo is None
    # end Pair Task 20
    assert RepoConfig(alias="a", path=Path("/r"), yolo=True).yolo is True
    example = Path(__file__).parents[1] / "config.example" / "repos.yaml"
    text = example.read_text()
    assert "yolo:" in text and "SECURITY" in text
    yaml.safe_load(text)  # still valid YAML


# Pair Task 20: yolo everywhere. A yolo run (RunSpec.yolo) is never asked:
# what no grant covers is denied with a reason to the agent. Failure modes:
# 15. a remaining ask still raises an operator question; 16. the deny has no
# reason, or the wrong one, for the agent; 17. yolo turns a deny into an
# allow or changes AskUserQuestion; 18. Codex still asks (or leaves its
# sandbox) on a yolo run, or a non-yolo Codex run loses its approvals.
from switchboard.runtimes import policy as policy_mod  # noqa: E402
from switchboard.runtimes.codex import (  # noqa: E402
    APPROVAL,
    APPROVAL_YOLO,
    CodexRuntime,
    approval_for,
)


@pytest.mark.parametrize(
    "tool,inp,reason",
    [
        ("Write", {"file_path": "/etc/x"}, "DENY_YOLO_OUTSIDE"),
        ("Edit", {"file_path": ".git/config"}, "DENY_YOLO_OUTSIDE"),
        ("Read", {"file_path": "~/.ssh/id_ed25519"}, "DENY_YOLO_OUTSIDE"),
        ("Bash", {"command": "docker ps"}, "DENY_YOLO_UNSANDBOXED"),
        ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True},
         "DENY_YOLO_UNSANDBOXED"),
        ("mcp__switchboard_worker__ask_orchestrator", {}, "DENY_YOLO_ASK"),
    ],
)  # fmt: skip
def test_yolo_denies_what_no_grant_covers_with_a_reason(
    tmp_path, tool, inp, reason
) -> None:
    d = yolo(tool, inp, tmp_path, unsandboxed=frozenset({"docker"}), yolo=True)
    assert d.kind == "deny" and d.reason == getattr(policy_mod, reason)
    # not yolo (a stored grant only): the same call still asks
    assert yolo(tool, inp, tmp_path, unsandboxed=frozenset({"docker"})).kind == "ask"


def test_yolo_denies_a_changed_skill(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(hook_guard, "dirs_differ", lambda cwd: True)
    d = yolo("Skill", {"skill": "deploy"}, tmp_path, yolo=True)
    assert d == policy_mod.Decision("deny", policy_mod.DENY_YOLO_SKILL)


def test_yolo_without_a_sandbox_denies_bash(tmp_path) -> None:
    d = yolo("Bash", {"command": "ls && pwd"}, tmp_path, unsandboxed=None, yolo=True)
    assert d.reason == policy_mod.DENY_YOLO_UNSANDBOXED


def test_yolo_keeps_allows_denies_and_ask_user_question(tmp_path) -> None:
    assert yolo("Bash", {"command": CHAINED}, tmp_path, yolo=True).reason == (
        GRANT_ALLOWED + YOLO
    )
    web = yolo("WebFetch", {"url": "https://x"}, tmp_path, yolo=True)
    assert web.kind == "deny" and web.reason != policy_mod.DENY_YOLO_ASK
    ro = yolo("Edit", {"file_path": "src/a.py"}, tmp_path, "read_only", yolo=True)
    assert ro.kind == "deny" and ro.reason == policy_mod.DENY_EDIT
    ask = yolo("AskUserQuestion", {"questions": []}, tmp_path, yolo=True)
    assert ask.kind == "allow"


def test_yolo_deny_reason_table(tmp_path) -> None:
    f = policy_mod.yolo_deny_reason
    none = frozenset()
    assert f("Skill", {"skill": "x"}, tmp_path, unsandboxed=none) == (
        policy_mod.DENY_YOLO_SKILL
    )
    assert f("Bash", {"command": "ls"}, tmp_path, unsandboxed=None) == (
        policy_mod.DENY_YOLO_UNSANDBOXED
    )
    assert f("Bash", {"command": "ls"}, tmp_path, unsandboxed=none) == (
        policy_mod.DENY_YOLO_ASK
    )
    assert f("Glob", {"pattern": "../*"}, tmp_path, unsandboxed=none) == (
        policy_mod.DENY_YOLO_OUTSIDE
    )
    assert f("mcp__x__y", {}, tmp_path, unsandboxed=none) == policy_mod.DENY_YOLO_ASK


async def test_claude_yolo_spec_is_never_asked(tmp_path, monkeypatch) -> None:
    rt, client, s = await open_yolo(tmp_path)
    await rt.close(s.run_id)
    FakeClient.instances.clear()
    s = replace(s, yolo=True)
    await rt.start(s, "go")
    client = FakeClient.instances[0]
    rt.callbacks.answer = {"allow": True}  # would allow, if it were asked
    no = await client.options.can_use_tool("Edit", {"file_path": "/etc/x"}, CTX)
    assert isinstance(no, PermissionResultDeny)
    assert no.message == policy_mod.DENY_YOLO_OUTSIDE
    no = await client.options.can_use_tool("Bash", {"command": "docker ps"}, CTX)
    assert no.message == policy_mod.DENY_YOLO_UNSANDBOXED
    monkeypatch.setattr(hook_guard, "dirs_differ", lambda cwd: True)
    no = await client.options.can_use_tool("Skill", {"skill": "deploy"}, CTX)
    assert no.message == policy_mod.DENY_YOLO_SKILL
    assert not [e for e in rt.callbacks.events if e[0] == "question"]
    rt.callbacks.answer = {"answers": {"q": "a"}}
    ans = await client.options.can_use_tool(
        "AskUserQuestion", {"questions": [{"question": "q"}]}, CTX
    )
    assert isinstance(ans, PermissionResultAllow)
    assert rt.callbacks.events[-1][:2] == ("question", "decision")
    await rt.close(s.run_id)


def test_codex_approval_follows_the_spec(tmp_path) -> None:
    _, _, _, s = make_codex(tmp_path, {"turns": []})
    assert APPROVAL == "on-request" and APPROVAL_YOLO == "never"
    assert approval_for(s) == APPROVAL
    y = replace(s, yolo=True)
    assert approval_for(y) == APPROVAL_YOLO
    assert CodexRuntime._new_thread_params(y)["approvalPolicy"] == "never"
    turn = CodexRuntime._turn_params(y, "th", "go")
    assert turn["approvalPolicy"] == "never"
    assert turn["sandboxPolicy"]["type"] == "workspaceWrite"
    assert turn["sandboxPolicy"]["networkAccess"] is False
    assert CodexRuntime._turn_params(s, "th", "go")["approvalPolicy"] == APPROVAL
    # a read-only role keeps on-request: its readOnly sandbox writes nothing,
    # so its .switchboard/ artifacts arrive only as file-change approvals
    assert approval_for(replace(y, capability="read_only")) == APPROVAL
    # a Pair run is never yolo (L13), whatever built its spec
    assert replace(y, pair_role="reviewer").yolo is False



async def test_codex_yolo_read_only_escape_is_declined_never_asked(tmp_path) -> None:
    script = {
        "turns": [
            [
                {
                    "request": "item/commandExecution/requestApproval",
                    "name": "ap",
                    "params": {"itemId": "c1", "command": "curl x"},
                },
                {"complete": {"status": "completed"}},
            ]
        ]
    }
    fake, rt, cb, s = make_codex(tmp_path, script)
    s = replace(s, yolo=True, capability="read_only")
    await rt.start(s, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("question") == []
    reply = next(r for r in fake.records() if r.get("reply") == "ap")
    assert reply["message"]["result"]["decision"] == "decline"


# end Pair Task 20
