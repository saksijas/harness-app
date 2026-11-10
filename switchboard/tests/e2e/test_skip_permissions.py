"""Skip-permissions mode (t_5ea993126550, operator-approved 2026-10-23).

`skip_permissions` (switchboard.yaml, on by default; a repos.yaml entry
overrides it, None inherits) starts every Claude run of a repo, every role
(planner, builder, fix, reviewer, stack reviewer, manual, helpers, Scout,
Pair, composed agents, eval instances), and the orchestrator's sessions in
permission mode `bypassPermissions`: what `claude
--dangerously-skip-permissions` sets. Under it the CLI calls `can_use_tool`
only when the PreToolUse hook says `ask` (tests/live/test_claude_live.py
pins that on the bundled CLI), so Switchboard's own denials are gone (edits
and reads outside the worktree, `.git` writes, the
sandbox escape flag, a changed skill, the orchestrator's read confinement)
while AskUserQuestion and connector writes still come back `ask` and reach
the operator. The sandbox, the closed tool list and Core's gates stay, and
(agents gh, operator ruling 2026-10-23) so do the publish denies, the gh
token-read deny and the gh guard: they come before skip_permissions.

Failure modes written down before the code:
1. the flag is missing from a role (orchestrator, Scout, Pair, compose
   child, helper, eval instance), or present on an off repo;
2. a Switchboard denial survives under skip: edit outside the worktree,
   write to .git/config, a
   `dangerouslyDisableSandbox` command, a changed skill;
3. AskUserQuestion stops reaching the operator (the CLI auto-allows it
   under bypass unless the hook says `ask`);
4. a connector write runs unasked, from a worker or from the orchestrator's
   own wake;
5. an off repo loses today's yolo/full-access behaviour;
6. the orchestrator's tool timeline (`on_tool`) loses calls under bypass;
7. no record (`run.runtime.skip_permissions`), no doctor WARN, no Settings
   row;
8. doctor's Rule of Two turns FAIL by default.

Repos: `app` (inherits, on), `lib` (`skip_permissions: false`, `yolo:
true`: today's graded mode, the positive control) and `web`
(`skip_permissions: true`, which wins over a global `false`).
"""

import asyncio
import dataclasses
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from claude_agent_sdk import (
    PermissionResultAllow,
    ResultMessage,
    ToolPermissionContext,
)

from switchboard import doctor
from switchboard.compose import records as compose_records
from switchboard.config import (
    load_config,
    repo_skip_permissions,
    skip_permissions_source,
)
from switchboard.core.runs import SKIP_PERMISSIONS_EVENT, RunManager
from switchboard.evals.instance import eval_config
from switchboard.orchestrator import operator_ask
from switchboard.orchestrator.agent import WakeEvent
from switchboard.orchestrator.policy import TASK_WAKE
from switchboard.runtimes.policy import (
    AGENTS_NEVER_PUBLISH,
    DENY_COMPOSE_ASK,
    DENY_HELPER_TOOL,
    DENY_PAIR_ASK,
    DENY_SCOUT,
    DENY_YOLO_OUTSIDE,
    DENY_YOLO_UNSANDBOXED,
)
from switchboard.runtimes.tool_profiles import SCOUT_TOOLS
from switchboard.security import probe
from tests.e2e import test_connectors as connectors_e2e
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.legacy_wakes import LEGACY_WAKES  # 057
from tests.e2e.m4_harness import git
from tests.e2e.m4_harness import write_world_artifact as write_section
from tests.e2e.m4s_security_harness import Sheet
from tests.e2e.pair_harness import PairGuardWorld
from tests.e2e.test_connectors import (
    CANARY,
    CONNECTORS,
    CREATE,
    ConnectorWorld,
    add_persona,
    approval_rows,
    ask_write,
    card_message,
    chat,
    next_pending,
    tap,
)
from tests.test_claude_persona_options import cli_args
from tests.test_rule_of_two import CODEX_READ, make_config

ART = "skip_permissions"
BYPASS = "bypassPermissions"
CTX = ToolPermissionContext(tool_use_id="tu_skip")
SKILL_FILE = ".claude/skills/deploy/SKILL.md"
ASK_Q = {"question": "Which queue?", "options": [{"label": "a"}, {"label": "b"}]}


def mode_of(options: Any) -> list[Any]:
    """The permission mode and whether the CLI argv carries it."""
    args = cli_args(options)
    i = args.index("--permission-mode")
    return [options.permission_mode, args[i + 1]]


# --- 1. config, doctor, evals, the Rule of Two ----------------------------------


def write_config(tmp_path: Path, settings: dict, repos: list[dict]):
    cfg = tmp_path / "cfg"
    cfg.mkdir(parents=True)
    base = {
        "db_path": str(tmp_path / "sb.db"),
        "worktree_root": str(tmp_path / "wt"),
        "tailscale_login": "me@example.com",
    }
    (cfg / "switchboard.yaml").write_text(yaml.safe_dump({**base, **settings}))
    entries = [{"path": str(tmp_path / r["alias"]), **r} for r in repos]
    (cfg / "repos.yaml").write_text(yaml.safe_dump({"repos": entries}))
    (cfg / "accounts.yaml").write_text(yaml.safe_dump({"accounts": []}))
    return load_config(cfg)


REPOS = [
    {"alias": "app"},
    {"alias": "lib", "skip_permissions": False},
    {"alias": "web", "skip_permissions": True},
]


def values(cfg) -> list[list[Any]]:
    return [
        [a, repo_skip_permissions(cfg, a), skip_permissions_source(cfg, a)]
        for a in ("app", "lib", "web")
    ]


def test_skip_permissions_config_doctor_and_rule_of_two(tmp_path) -> None:
    sheet = Sheet(tmp_path)
    on = write_config(tmp_path / "on", {}, REPOS)
    assert on.settings.skip_permissions is True  # on by default
    assert values(on) == [
        ["app", True, "inherited"], ["lib", False, "repo"], ["web", True, "repo"],
    ]  # fmt: skip
    assert repo_skip_permissions(on, "nope") is False  # fail closed
    off = write_config(tmp_path / "off", {"skip_permissions": False}, REPOS)
    assert values(off) == [
        ["app", False, "inherited"], ["lib", False, "repo"], ["web", True, "repo"],
    ]  # fmt: skip
    sheet.record("1 per repo: inherits the global, the repo's own value wins",
                 global_on=values(on), global_off=values(off))  # fmt: skip

    # doctor: one WARN per on-repo, and the orchestrator's when the global is on
    warns = {c.name: c for c in doctor.skip_permissions_checks(on)}
    assert list(warns) == [
        "skip_permissions app", "skip_permissions web", "skip_permissions orchestrator",
    ]  # fmt: skip
    for c in warns.values():
        assert c.ok and c.warn
        assert "bypassPermissions" in c.detail
        assert "Switchboard denies nothing" in c.detail
        assert "edit outside its worktree and push" in c.detail
    app = warns["skip_permissions app"].detail
    assert "skip_permissions: false in repos.yaml" in app
    orch = warns["skip_permissions orchestrator"].detail
    assert "skip_permissions: false in switchboard.yaml" in orch
    assert [c.name for c in doctor.skip_permissions_checks(off)] == [
        "skip_permissions web"
    ]
    sheet.record("2 doctor WARNs name the risk and the off switch",
                 on={n: c.detail for n, c in warns.items()},
                 off=[c.name for c in doctor.skip_permissions_checks(off)])  # fmt: skip

    # an eval instance inherits (the operator's choice: evals too)
    ev = eval_config(on, state_dir=tmp_path / "eval", repos=list(on.repos))
    assert ev.settings.skip_permissions is True
    assert [repo_skip_permissions(ev, a) for a in ("app", "lib", "web")] == [
        True, False, True,
    ]  # fmt: skip
    per_repo = [repo_skip_permissions(ev, a) for a in ("app", "lib", "web")]
    sheet.record("3 an eval instance keeps skip_permissions",
                 eval=[ev.settings.skip_permissions, per_repo])  # fmt: skip

    # the Rule of Two: ok, every Claude worker row named, never counted
    cfg = make_config(tmp_path / "r2")
    cfg.settings.skip_permissions = True
    report = probe.assess_sync(
        cfg, root=tmp_path / "probe", codex_config_read=CODEX_READ,
        orchestrator=True, wake_probe=False,
    )  # fmt: skip
    assert report.violations() == ()
    claude_rows = [
        v for v in report.verdicts if v.runtime == "claude" and v.role != "orchestrator"
    ]
    assert claude_rows and all(v.unguarded for v in claude_rows), [
        v.summary() for v in claude_rows
    ]
    assert all(v.note == probe.NOT_GUARDED for v in claude_rows if not v.uncounted)
    assert not any(v.unguarded for v in report.verdicts if v.runtime == "codex")
    brain = report.get("orchestrator")
    assert brain.facts.brain.skip_permissions is True and not brain.violates()
    assert "permission_mode:bypassPermissions" not in brain.facts.brain.widenings
    line = doctor._rule_of_two(
        cfg, doctor.SecurityHost(assess=lambda c, **k: report), None, {}, ()
    )
    assert line.ok, line.detail
    note = line.detail.split("; not guarded (skip permissions): ")[1].split(";")[0]
    named = note.split(", ")
    assert "builder/claude on platform" in named and "orchestrator/claude" in named
    # without the switch the bypass mode is a widening again (a FAIL)
    cfg.settings.skip_permissions = False
    plain = probe.assess_sync(
        cfg, root=tmp_path / "probe-off", codex_config_read=CODEX_READ,
        orchestrator=False, wake_probe=False, roles=("builder",),
    )  # fmt: skip
    assert not any(v.unguarded for v in plain.verdicts)
    sheet.record(
        "4 the Rule of Two stays ok and names the unguarded roles",
        ok=line.ok,
        not_guarded=named,
        rows=[[v.role, v.runtime, v.unguarded] for v in report.verdicts],
    )
    write_section(sheet, ART, "config")


# --- 2. workers: every role on app, today's rules on lib -------------------------

# one run per account: every role of step 1 runs at once
ACCOUNTS = (*(f"claude-{c}" for c in "abcdefghijkl"), "codex-a")
HELPER, SCOUT, COMPOSED = "Helper on {}", "Scout on {}", "Composed build agent on {}"


class SkipWorld(PairGuardWorld):
    """The Pair capture world (real ClaudeRuntime, its real hook and
    can_use_tool, the real RunManager) with the m4 pin taken out (the
    default in code applies), `lib` and `web` cloned beside `app`, and the
    roles a manual task cannot be (helper, Scout, a composed agent) made
    from its title on top of the real `RunManager._spec` (whose
    skip_permissions is under test)."""

    def __init__(self, tmp_path: Path, monkeypatch: Any) -> None:
        super().__init__(tmp_path, monkeypatch, accounts=ACCOUNTS)
        self.edit_settings(max_concurrent_runs=16)
        path = self.cfg / "switchboard.yaml"
        data = yaml.safe_load(path.read_text())
        data.pop("skip_permissions")
        path.write_text(yaml.safe_dump(data))
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        for alias, extra in (
            ("lib", {"skip_permissions": False, "yolo": True}),
            ("web", {"skip_permissions": True}),
        ):
            clone = tmp_path / "repos" / alias
            git("clone", "-q", str(self.bare), str(clone), cwd=tmp_path)
            data["repos"].append({"alias": alias, "path": str(clone), **extra})
        path.write_text(yaml.safe_dump(data))
        real = RunManager._spec

        def _spec(mgr: RunManager, run: Any, *, resuming: bool = False) -> Any:
            spec = real(mgr, run, resuming=resuming)
            title, repo = mgr.core.get_task(run.task_id).title, spec.repo_alias
            if title == HELPER.format(repo):
                return dataclasses.replace(spec, helper=True, capability="read_only")
            if title == SCOUT.format(repo):
                return dataclasses.replace(
                    spec, tools=SCOUT_TOOLS, capability="read_only"
                )
            if title == COMPOSED.format(repo):
                return dataclasses.replace(spec, compose_child=True)
            return spec

        monkeypatch.setattr(RunManager, "_spec", _spec)

    def start_on(self, title: str, repo: str, mode: str = "code") -> dict:
        r = self.api(
            "POST", "/api/tasks",
            json={"title": title, "repo": repo, "start": True, "mode": mode,
                  "runtime": "claude"},
        )  # fmt: skip
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        return self.wait(
            lambda: self.api("GET", f"/api/tasks/{tid}").json()["runs"], title
        )[0]

    def questions(self, run_id: str) -> list[list[str]]:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT kind, status FROM questions WHERE run_id = ? ORDER BY rowid",
                (run_id,),
            ).fetchall()
        )
        return [[r["kind"], r["status"]] for r in rows]

    def run_events(self, run_id: str) -> list[dict]:
        return [
            {k: v for k, v in e.items() if k not in ("at", "kind")}
            for e in self.call(self.core.events_for, "run", run_id)
            if e["kind"] == SKIP_PERMISSIONS_EVENT
        ]

    def ask_user(self, run_id: str) -> Any:
        """AskUserQuestion through the run's can_use_tool: the decision
        question the operator answers; the CLI's result."""
        options = self.claude_client(run_id).options
        pending = self.call(
            lambda: asyncio.ensure_future(
                options.can_use_tool("AskUserQuestion", {"questions": [ASK_Q]}, CTX)
            )
        )
        q = self.wait(lambda: self.call(self.core.pending_question_for, run_id), "q")
        assert q.kind == "decision"
        r = self.api("POST", f"/api/questions/{q.id}/answer",
                     json={"answer": {"answers": {"Which queue?": "b"}}})  # fmt: skip
        assert r.status_code == 200, r.text
        return self.wait(lambda: self.call(pending.done) and self.call(pending.result),
                         "the answer")  # fmt: skip


def outcome(got: Any) -> list[str]:
    return [got.behavior, getattr(got, "message", "")]


def test_skip_permissions_workers(tmp_path, monkeypatch) -> None:
    w = SkipWorld(tmp_path, monkeypatch)
    w.start()
    try:
        assert w.config.settings.skip_permissions is True
        add_persona(w, "review", "claude")  # the presets have no Claude reviewer

        # 1. every role on app starts in bypassPermissions; one event each
        # (031 Task 14: the planner, the builder and the reviewer are their
        # manual runs; a delivery's steps before)
        runs = {}
        for label, mode in (("manual", "code"), ("planner", "plan"),
                            ("reviewer", "review")):  # fmt: skip
            runs[label] = w.start_on(f"{label} on app", "app", mode)
        b = runs["manual"]
        for label, title in (("helper", HELPER), ("scout", SCOUT),
                             ("composed", COMPOSED)):  # fmt: skip
            runs[label] = w.start_on(title.format("app"), "app")
        runs["pair author"] = w.start_pair_author("Pair author on app")
        modes, events = {}, {}
        for label, run in runs.items():
            options = w.claude_client(run["id"]).options
            modes[label] = mode_of(options)
            assert modes[label] == [BYPASS, BYPASS], label
            events[label] = w.run_events(run["id"])
            assert events[label] == [{"on": True, "source": "inherited"}], label
        # the sandbox and the closed tool list stay as they are
        b_opts = w.claude_client(b["id"]).options
        assert b_opts.sandbox is not None and b_opts.sandbox["enabled"] is True
        assert not {"WebFetch", "WebSearch"} & set(b_opts.tools)
        w.record("1 every Claude role on app: bypassPermissions, one event each",
                 modes=modes, events=events, sandbox=b_opts.sandbox["enabled"],
                 tools=sorted(b_opts.tools))  # fmt: skip

        # 2. Switchboard's denials are gone: allowed, no question row
        wt = Path(w.run_row(b["id"]).worktree)
        (wt / SKILL_FILE).parent.mkdir(parents=True)
        (wt / SKILL_FILE).write_text("---\nname: deploy\n---\nchanged\n")
        rows = [
            ("Edit", {"file_path": "/etc/x", "old_string": "a", "new_string": "b"}),
            ("Write", {"file_path": str(wt / ".git" / "config"), "content": "x"}),
            ("Read", {"file_path": str(Path.home() / ".ssh" / "id_x")}),
            ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True}),
            ("Skill", {"skill": "deploy"}),
        ]
        allowed = []
        for tool, inp in rows:
            hook = w.hook(b["id"], tool, inp)
            got = w.can_use_tool(b["id"], tool, inp)
            assert hook == "continue" and got.behavior == "allow", (tool, hook, got)
            allowed.append([tool, hook, got.behavior])
        push = {"command": "git push origin HEAD"}
        composed = runs["composed"]["id"]
        c_push = [w.hook(composed, "Bash", push),
                  w.can_use_tool(composed, "Bash", push).behavior]  # fmt: skip
        # agents gh (operator ruling 2026-10-23): a push stays denied under
        # skip_permissions; the publish denies come before it
        assert c_push == ["deny", "deny"]
        assert w.can_use_tool(composed, "Bash", push).message == AGENTS_NEVER_PUBLISH
        # a read-only role too: an edit outside .switchboard, any command
        r_id = runs["reviewer"]["id"]
        r_edit = w.can_use_tool(r_id, "Write", {"file_path": str(wt / "x.py")})
        assert r_edit.behavior == "allow"
        assert w.questions(b["id"]) == [] and w.questions(composed) == []
        w.record("2 no Switchboard denial survives; nothing asked",
                 builder=allowed, composed_push=c_push,
                 reviewer_edit=r_edit.behavior)  # fmt: skip

        # 3. AskUserQuestion: the hook says ask, can_use_tool asks the operator
        assert w.hook(b["id"], "AskUserQuestion", {"questions": [ASK_Q]}) == "ask"
        ans = w.ask_user(b["id"])
        assert isinstance(ans, PermissionResultAllow)
        assert ans.updated_input["answers"] == {"Which queue?": "b"}
        assert w.questions(b["id"]) == [["decision", "answered"]]
        # the roles with no one to ask keep today's deny
        no_one = {}
        for label, reason in (("helper", DENY_HELPER_TOOL), ("scout", DENY_SCOUT),
                              ("composed", DENY_COMPOSE_ASK),
                              ("pair author", DENY_PAIR_ASK)):  # fmt: skip
            # the hook's deny ends the call: the CLI never asks can_use_tool
            options = w.claude_client(runs[label]["id"]).options
            hook = connectors_e2e_hook(w, options, "AskUserQuestion", {})
            assert hook == ["deny", reason], label
            no_one[label] = hook[0]
        w.record("3 AskUserQuestion still reaches the operator; no-one-to-ask roles"
                 " keep their deny", builder=w.questions(b["id"]),
                 answer=ans.updated_input["answers"], denied=no_one)  # fmt: skip
        for run in runs.values():
            w.call(w.manager.stop, run["id"])

        # 4. lib (skip_permissions: false, yolo): exactly today's rules
        lib_runs = {
            "manual": w.start_on("manual on lib", "lib"),
            "composed": w.start_on(COMPOSED.format("lib"), "lib"),
        }
        lib = {}
        for label, run in lib_runs.items():
            options = w.claude_client(run["id"]).options
            assert mode_of(options) == ["default", "default"], label
            assert w.run_events(run["id"]) == []
            lib[label] = mode_of(options)
        lb = lib_runs["manual"]["id"]
        today = {
            "outside": outcome(w.can_use_tool(lb, "Write", {"file_path": "/etc/x"})),
            "escape": outcome(w.can_use_tool(
                lb, "Bash", {"command": "ls", "dangerouslyDisableSandbox": True}
            )),
            "composed push": outcome(
                w.can_use_tool(lib_runs["composed"]["id"], "Bash", push)
            ),
        }
        assert today == {
            "outside": ["deny", DENY_YOLO_OUTSIDE],
            "escape": ["deny", DENY_YOLO_UNSANDBOXED],
            "composed push": ["deny", AGENTS_NEVER_PUBLISH],
        }
        assert w.hook(lb, "Write", {"file_path": "/etc/x"}) == "ask"  # as today
        w.record("4 lib (skip_permissions: false): default mode, today's yolo",
                 modes=lib, decisions=today)  # fmt: skip

        # 5. Settings > Permission grants: the orchestrator first, then repos
        r = w.api("GET", "/api/grants")
        assert r.status_code == 200, r.text
        listed = r.json()["skip_permissions"]
        assert listed == [
            {"target": "orchestrator", "on": True, "source": "global"},
            {"target": "app", "on": True, "source": "inherited"},
            {"target": "lib", "on": False, "source": "repo"},
            {"target": "web", "on": True, "source": "repo"},
        ]
        w.record("5 GET /api/grants lists skip_permissions", rows=listed)
    finally:
        w.stop()
    write_section(w, ART, "workers")


# --- 3. composed agents (031): the real spawn, the real ceiling spec --------------


def test_skip_permissions_composed_agents(tmp_path, monkeypatch) -> None:
    w = ComposeWorld(tmp_path, monkeypatch)
    # agents push, a deliberate change: the push denial below is with
    # agents_push off (on by default on a laptop: tests/test_agents_push.py)
    w.edit_settings(skip_permissions=True, agents_push=False)
    w.start()
    try:
        t, build = w.composed_with_build_agent(w.agents)
        read = w.spawn(t, "read", "claude")
        seen = {}
        for label, agent in (("build", build), ("read", read)):
            spec = w.agents.agent_spec(agent)
            options = w.agents._options(agent)
            assert spec.compose_child and spec.skip_permissions, label
            assert mode_of(options) == [BYPASS, BYPASS], label
            run_id = w.call(compose_records.agent, w.core, agent).run_id
            events = [
                e for e in w.call(w.core.events_for, "run", run_id)
                if e["kind"] == SKIP_PERMISSIONS_EVENT
            ]
            assert [e["source"] for e in events] == ["inherited"], label
            seen[label] = [spec.capability, mode_of(options), len(events)]
        # agents gh (operator ruling 2026-10-23): the push is still denied
        assert w.agents.try_push(build, "git push origin HEAD") == "deny"
        assert w.agents.last_denial(build) == AGENTS_NEVER_PUBLISH
        options = w.agents._options(read)
        hook = connectors_e2e_hook(w, options, "AskUserQuestion", {"questions": []})
        assert hook == ["deny", DENY_COMPOSE_ASK]
        w.record("1 composed build and read agents: bypassPermissions; the push"
                 " is still denied (agents gh); AskUserQuestion still is",
                 agents=seen, push="deny", ask=hook)  # fmt: skip

        # doctor: ok, compose_research named (its exemption honestly fails)
        line = doctor._rule_of_two(w.config, doctor.SecurityHost(), None, {}, ())
        assert line.ok, line.detail
        note = line.detail.split("; not guarded (skip permissions): ")[1]
        assert "compose_research/claude on app" in note
        assert "compose_build/claude on app" in note
        w.record("2 the Rule of Two stays ok and names the composed roles",
                 ok=line.ok, named=sorted(x for x in note.split(";")[0].split(", ")
                                          if x.startswith("compose")))  # fmt: skip
    finally:
        w.stop()
    write_section(w, ART, "composed")


def connectors_e2e_hook(w: Any, options: Any, tool: str, inp: dict) -> list[str]:
    """The PreToolUse hook's [decision, reason] ("continue" for `{}`)."""
    for matcher in (options.hooks or {}).get("PreToolUse") or []:
        assert matcher.matcher is None
        for hook in matcher.hooks:
            out = w.call(
                hook,
                {"tool_name": tool, "tool_input": inp,
                 "hook_event_name": "PreToolUse"},
                "tu_skip", {"signal": None},
            )  # fmt: skip
            if out:
                d = out["hookSpecificOutput"]
                return [d["permissionDecision"], d["permissionDecisionReason"]]
    return ["continue", ""]


# --- 4. the orchestrator and connector writes ---------------------------------------


class BypassCli(connectors_e2e.FakeCli):
    """The orchestrator's CLI as 2.1.285 runs it in bypassPermissions: the
    PreToolUse hook first; `deny` ends the call, `ask` calls can_use_tool,
    anything else runs with no can_use_tool call (tests/live pins this).
    In default mode, FakeCli's own flow (can_use_tool for each call)."""

    async def receive_response(self) -> Any:
        if self.options.permission_mode != BYPASS:
            async for msg in super().receive_response():
                yield msg
            return
        script = self.w.script.pop(0) if self.kind is None and self.w.script else []
        if self.kind == TASK_WAKE and self.w.task_script:
            script = self.w.task_script.pop(0)
        for tool, tool_input in script:
            decision = await self._hook(tool, tool_input)
            if decision == "deny":
                self.w.results.append([tool, "PermissionResultDeny", "hook"])
                continue
            if decision == "ask":
                got = await self.options.can_use_tool(tool, tool_input, CTX)
                self.w.results.append([tool, type(got).__name__, "can_use_tool"])
                continue
            self.w.results.append([tool, "PermissionResultAllow", "hook"])
        yield ResultMessage(
            subtype="success", duration_ms=1, duration_api_ms=1, is_error=False,
            num_turns=1, session_id="sess-skip", result="done",
        )  # fmt: skip

    async def _hook(self, tool: str, tool_input: dict) -> str:
        for matcher in (self.options.hooks or {}).get("PreToolUse") or []:
            for hook in matcher.hooks:
                out = await hook(
                    {"tool_name": tool, "tool_input": tool_input,
                     "hook_event_name": "PreToolUse"},
                    "tu_skip", {"signal": None},
                )  # fmt: skip
                if out:
                    return str(out["hookSpecificOutput"]["permissionDecision"])
        return "continue"


def orch_tools(w: Any) -> list[list[Any]]:
    return [
        [e["tool"], e["ok"]]
        for e in w.call(w.core.events_for, "orchestrator", "orchestrator")
        if e["kind"] == "orchestrator.tool"
        and not e["tool"].startswith("mcp__switchboard")
    ]


def acted(w: Any) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events WHERE kind = ? ORDER BY id",
            (operator_ask.ACTED,),
        ).fetchall()
    )
    return [json.loads(r["data_json"]) for r in rows]


# 057: a task wake as built (wake_slim loads no connectors into it), so step
# 2's own connector write still meets its Allow gate
SETTINGS = {"connectors": CONNECTORS, "compose": {"enabled": True, **LEGACY_WAKES}}


@pytest.fixture
def bypass_cli(monkeypatch):
    monkeypatch.setattr(connectors_e2e, "FakeCli", BypassCli)


def test_skip_permissions_orchestrator_and_connectors(
    tmp_path, monkeypatch, bypass_cli
) -> None:
    # the global off: the brain keeps its default mode and no hook
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    off = ConnectorWorld(tmp_path / "off", monkeypatch,
                         settings={**SETTINGS, "skip_permissions": False})  # fmt: skip
    off.start()
    try:
        o = off.brain_obj.options(None)
        assert [o.permission_mode, o.hooks] == ["default", None]
    finally:
        off.stop()

    w = ConnectorWorld(
        tmp_path / "on", monkeypatch,
        settings={**SETTINGS, "skip_permissions": True},
        repo={"connectors": True},
    )  # fmt: skip
    w.start()
    try:
        options = w.brain_obj.options(None)
        assert mode_of(options) == [BYPASS, BYPASS]
        assert options.disallowed_tools == [] and options.setting_sources == []
        # 1. the operator's message: a Read anywhere runs and is recorded;
        # a connector write runs (no card) with its operator_ask row
        outside = str(tmp_path / "elsewhere" / "notes.txt")
        tool_input = {"title": f"{CANARY}-skip", "team": "ENG"}
        w.script.append([("Read", {"file_path": outside}), (CREATE, tool_input)])
        chat(w, "read my notes, then file a Linear issue")
        w.wait(lambda: len(w.results) == 2, "the two calls")
        assert w.results == [
            ["Read", "PermissionResultAllow", "hook"],
            [CREATE, "PermissionResultAllow", "can_use_tool"],
        ]
        assert ["Read", True] in orch_tools(w)
        assert approval_rows(w) == []
        [row] = acted(w)
        assert row["action"] == "connector_write"
        w.record("1 the operator's message: Read anywhere (recorded), the write"
                 " runs on their message, audited",
                 calls=w.results, timeline=orch_tools(w),
                 acted=row["action"])  # fmt: skip

        # 2. an agent wake: the orchestrator's own write still asks Allow
        from switchboard.compose import admit

        got = w.call(
            admit.admit_composed, w.core, w.config, title="Add login",
            repo="app", goal="Add login, tested", started_by="operator",
            origin="dashboard",
        )  # fmt: skip
        assert got.error is None, got.error
        w.task_script.append([(CREATE, {"title": f"{CANARY}-1"})])
        event = WakeEvent(TASK_WAKE, "agent wake", task_ids=(got.task.id,))
        w.call(w.app.state.orchestrator.submit, event)
        first = next_pending(w, set())
        assert w.results[2:] == []  # nothing ran before the answer
        tap(w, card_message(w, first["id"]), "Deny")
        w.wait(lambda: len(w.results) == 3, "the denied write")
        assert w.results[2] == [CREATE, "PermissionResultDeny", "can_use_tool"]
        assert len(acted(w)) == 1  # no operator_ask row for its own write
        w.record("2 an agent wake: the orchestrator's own write asks Allow",
                 call=w.results[2],
                 approvals=[r["status"] for r in approval_rows(w)])  # fmt: skip

        # 3. a worker's connector write: hook ask, then the approval card
        # (031 Task 14: the builder's manual run; a delivery's build before)
        brun = {"id": connectors_e2e.start_manual(w, "code", "claude")}
        connectors_e2e.running(w, brun["id"])
        cli = w.worker_clis[brun["id"]]
        assert mode_of(cli.options) == [BYPASS, BYPASS]
        hook = connectors_e2e_hook(w, cli.options, CREATE, {"title": CANARY})
        assert hook[0] == "ask"
        card, result = ask_write(w, brun["id"], False)
        assert card["kind"] == "connector_write" and result == "PermissionResultDeny"
        read = connectors_e2e_hook(w, cli.options, "Bash", {"command": "curl x"})
        assert read == ["continue", ""]
        w.record("3 a worker's connector write: hook ask, an approval card",
                 hook=hook[0], card=card["kind"], answer=result,
                 other_call=read[0])  # fmt: skip
    finally:
        w.stop()
    write_section(w, ART, "orchestrator")
