"""Full-access mode (t_89d034dd7471, operator-approved 2026-10-22).

`full_access` is on by default on a macOS laptop (switchboard.yaml
`full_access` unset, inherited by every repo whose repos.yaml entry does
not say `full_access: false`); elsewhere it is opt-in (an explicit `true`,
with doctor's WARN). On a laptop a full-access build run works like the operator's own
Claude in yolo mode: no Bash sandbox, full network (the web tools too), the
operator's whole environment (SSH agent and gh login included), and nobody
is asked about Bash, edits, reads or skills. A Codex build run gets the
`dangerFullAccess` sandbox with approvals off and the environment passed
through.

What stays: model-credential envs blanked (but the account's own
`model_key_env`), CLAUDE_CONFIG_DIR pinned to the run's account, the git
config pin, AskUserQuestion reaching the operator, connector writes asked,
031's AGENTS_NEVER_PUBLISH for composed agents. Planners, reviewers,
helpers, Scout and Pair runs keep today's rules; a repo with `full_access:
false` keeps today's yolo; a server (`worker_user`) ignores the key.

One capture world (`FullAccessWorld`): `app` inherits the default, `lib`
says `full_access: false` (and `yolo: true`, today's graded mode).

Failure modes written down before the code:
1. full access applied where it must not be: a planner, a reviewer, a Pair
   run, a helper, a repo with `full_access: false`, a server;
2. a full-access build run still sandboxed, still asking (a question row
   for docker, curl, an escape flag, an edit outside the worktree, a read
   of ~/.ssh, a changed skill), or without the web tools;
3. the env still blanks the operator's SSH agent, or (agents gh) keeps the
   operator's GH_TOKEN instead of the daemon's gh login, or stops
   blanking a model key (the run would bill an API key, not its account),
   or CLAUDE_CONFIG_DIR is not the run's account;
4. AskUserQuestion stops reaching the operator;
5. a composed agent's `git push` slips through (031's floor);
6. Codex: a wrong sandbox or approval name (silently ignored: the run
   stays sandboxed), the env still an allowlist, or approvals turned off
   while connectors are set;
7. no record that a run had full access (`run.runtime.full_access`);
8. doctor silent about it, or not saying a server ignores it;
9. on by default off macOS (a Linux laptop is opt-in).
"""

import asyncio
import dataclasses
import os
from pathlib import Path

import yaml
from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext

from switchboard import config as config_mod
from switchboard import doctor
from switchboard.config import (
    full_access_source,
    load_config,
    repo_full_access,
)
from switchboard.core.runs import RunManager
from switchboard.runtimes import codex as codex_rt
from switchboard.runtimes.policy import (
    AGENTS_NEVER_PUBLISH,
    DENY_EDIT,
    DENY_YOLO_OUTSIDE,
)
from switchboard.workflow.prompting import FULL_ACCESS_LINE
from tests.e2e.fa_harness import (
    GH_TOKEN,
    MODEL_KEY,
    SSH_SOCK,
    FullAccessWorld,
    effective_env,
)
from tests.e2e.m4_harness import codex_received, codex_script

ARTIFACT = "full_access"
SKILL_FILE = ".claude/skills/deploy/SKILL.md"
CTX_ASK = ToolPermissionContext(tool_use_id="tu_fa_ask")
COMPOSED = "Composed build agent on app"


# --- the config: default, opt-out, server -------------------------------------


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


def checks_by_name(cfg) -> dict[str, doctor.Check]:
    return {c.name: c for c in doctor.full_access_checks(cfg)}


def test_full_access_default_opt_out_and_server(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    repos = [{"alias": "app"}, {"alias": "lib", "full_access": False},
             {"alias": "web", "full_access": True}]  # fmt: skip
    cfg = write_config(tmp_path / "laptop", {}, repos)
    assert cfg.settings.full_access is None  # unset: the platform decides
    got = [[a, repo_full_access(cfg, a), full_access_source(cfg, a)]
           for a in ("app", "lib", "web")]  # fmt: skip
    assert got == [["app", True, "inherited"], ["lib", False, "repo"],
                   ["web", True, "repo"]]  # fmt: skip
    warn = checks_by_name(cfg)
    assert sorted(warn) == ["full_access app", "full_access web"]
    app = warn["full_access app"]
    assert app.ok and app.warn
    assert "no sandbox, full network" in app.detail
    assert "SSH agent and gh login" in app.detail
    assert "could push outside Core" in app.detail
    assert "set full_access: false in repos.yaml" in app.detail

    off = write_config(tmp_path / "off", {"full_access": False}, repos)
    assert [repo_full_access(off, a) for a in ("app", "lib", "web")] == [
        False, False, True,
    ]  # fmt: skip

    server = write_config(
        tmp_path / "server",
        {"worker_user": "sbworker", "worker_cli": "/usr/local/bin/sb-worker"},
        repos,
    )
    assert [repo_full_access(server, a) for a in ("app", "web")] == [False, False]
    assert full_access_source(server, "web") == "server"
    [ignored] = doctor.full_access_checks(server)
    assert ignored.ok and ignored.warn
    assert ignored.detail.startswith("full_access ignored (server mode)")

    # fullaccess fixes: a Linux laptop is opt-in: unset is off; an explicit
    # true (switchboard.yaml or the repo's entry) opts in, and doctor WARNs
    monkeypatch.setattr(config_mod, "MACOS", False)
    linux = write_config(tmp_path / "linux", {}, repos)
    assert [repo_full_access(linux, a) for a in ("app", "lib", "web")] == [
        False, False, True,
    ]  # fmt: skip
    assert sorted(checks_by_name(linux)) == ["full_access web"]
    opted = write_config(tmp_path / "linux-on", {"full_access": True}, repos)
    assert [repo_full_access(opted, a) for a in ("app", "lib", "web")] == [
        True, False, True,
    ]  # fmt: skip
    assert sorted(checks_by_name(opted)) == ["full_access app", "full_access web"]


# --- the world --------------------------------------------------------------------


def outcome(got) -> list:
    return [got.behavior, getattr(got, "message", "")]


def mark_composed(w: FullAccessWorld, monkeypatch) -> None:
    """A task titled COMPOSED gets its run's RunSpec as 031 Task 6 builds a
    composed build agent's (compose_child)."""
    real = RunManager._spec

    def _spec(mgr: RunManager, run, *, resuming: bool = False):
        spec = real(mgr, run, resuming=resuming)
        if mgr.core.get_task(run.task_id).title == COMPOSED:
            return dataclasses.replace(spec, compose_child=True)
        return spec

    monkeypatch.setattr(RunManager, "_spec", _spec)


def test_full_access(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)  # fullaccess fixes
    w = FullAccessWorld(tmp_path, monkeypatch)
    log = codex_script(w, {"turns": []})
    mark_composed(w, monkeypatch)
    w.start()
    try:
        assert w.config.settings.full_access is None  # fullaccess fixes
        assert [repo_full_access(w.config, a) for a in ("app", "lib")] == [True, False]

        # 1. app's Builder: no sandbox, web tools, the operator's env (031
        # Task 14: its manual run; a delivery's build step before)
        b = w.start_on("Queue 409 (full access)", "app")
        options = w.claude_client(b["id"]).options
        assert options.sandbox is None
        assert {"WebFetch", "WebSearch"} <= set(options.tools)
        env = effective_env(options)
        account = w.account_dir(b["id"])
        facts = {
            "SSH_AUTH_SOCK": env.get("SSH_AUTH_SOCK") == SSH_SOCK,
            # agents gh: the daemon's gh login replaces the operator's token
            "GH_TOKEN blanked, gh_config_dir instead": env.get("GH_TOKEN") == ""
            and env.get("GH_CONFIG_DIR") == str(w.gh_dir),
            "HOME": env.get("HOME") == str(Path.home()),
            "PATH": env.get("PATH") == os.environ["PATH"],
            "ANTHROPIC_API_KEY blanked": env.get("ANTHROPIC_API_KEY") == "",
            "CLAUDE_CONFIG_DIR is the account": env.get("CLAUDE_CONFIG_DIR")
            == str(account),
            "git pinned": "GIT_DIR" in (options.env or {})
            or "GIT_CONFIG_COUNT" in (options.env or {}),
        }
        assert all(facts.values()), facts
        assert MODEL_KEY not in (options.env or {}).values()
        spec = w.manager._spec(w.run_row(b["id"]))
        assert spec.full_access is True
        assert w.run_events(b["id"], "run.runtime.full_access") == [
            {"on": True, "source": "inherited"}
        ]
        # (031 Task 14: the full-access brief line was Deliver's build
        # templates'; a manual run's prompt never had it)
        w.record(
            "1 app's Builder: no sandbox, web tools, the operator's env, model "
            "keys blanked, recorded",
            sandbox=options.sandbox,
            web_tools=sorted({"WebFetch", "WebSearch"} & set(options.tools)),
            env=facts,
            event=w.run_events(b["id"], "run.runtime.full_access"),
        )

        # 2. nothing is asked: docker, curl, an escape flag, outside edits,
        # a read of ~/.ssh, a changed skill
        wt = Path(w.run_row(b["id"]).worktree)
        (wt / SKILL_FILE).parent.mkdir(parents=True)
        (wt / SKILL_FILE).write_text("---\nname: deploy\n---\nchanged\n")
        rows = [
            ("Bash", {"command": "docker run x"}),
            ("Bash", {"command": "curl https://example.com"}),
            ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True}),
            ("Edit", {"file_path": "/etc/x", "old_string": "a", "new_string": "b"}),
            ("Read", {"file_path": str(Path.home() / ".ssh" / "id_x")}),
            ("Skill", {"skill": "deploy"}),
            ("WebFetch", {"url": "https://example.com", "prompt": "read"}),
        ]
        allowed = []
        for tool, inp in rows:
            got = w.can_use_tool(b["id"], tool, inp)
            hook = w.hook(b["id"], tool, inp)
            assert got.behavior == "allow" and hook == "continue", (tool, inp, got)
            allowed.append([tool, got.behavior, hook])
        assert w.questions(b["id"]) == []
        w.record("2 every call runs unasked; no question row", calls=allowed,
                 questions=w.questions(b["id"]))  # fmt: skip

        # 3. AskUserQuestion still reaches the operator (a decision)
        q = {"question": "Which queue?", "options": [{"label": "a"}]}
        pending = w.call(
            lambda: asyncio.ensure_future(
                options.can_use_tool("AskUserQuestion", {"questions": [q]}, CTX_ASK)
            )
        )
        dq = w.wait(
            lambda: w.call(w.core.pending_question_for, b["id"]), "the decision"
        )
        assert dq.kind == "decision"
        r = w.api("POST", f"/api/questions/{dq.id}/answer",
                  json={"answer": {"answers": {"Which queue?": "a"}}})  # fmt: skip
        assert r.status_code == 200, r.text
        ans = w.wait(lambda: w.call(pending.done) and w.call(pending.result), "answer")
        assert isinstance(ans, PermissionResultAllow)
        w.record("3 AskUserQuestion still asks the operator",
                 questions=w.questions(b["id"]))  # fmt: skip

        # 4. the Planner keeps its sandbox and its rules (its manual run)
        w.call(w.manager.stop, b["id"])  # its account back
        prun = w.start_on("Planner on app (full access)", "app", mode="plan")
        p_opts = w.claude_client(prun["id"]).options
        p_spec = w.manager._spec(w.run_row(prun["id"]))
        assert p_opts.sandbox is not None and p_opts.sandbox["enabled"] is True
        assert not {"WebFetch", "WebSearch"} & set(p_opts.tools)
        assert p_spec.full_access is False
        assert w.run_events(prun["id"], "run.runtime.full_access") == []
        assert p_opts.env.get("SSH_AUTH_SOCK") == ""  # blanked, as today
        assert FULL_ACCESS_LINE not in w.claude_client(prun["id"]).queries[0]
        w.record(
            "4 the Planner: sandboxed, today's env and rules",
            sandbox=p_opts.sandbox["enabled"],
            spec=p_spec.full_access,
        )

        # 5. a Codex reviewer on app: read-only, approvals on-request
        rv = w.start_on("Codex reviewer on app", "app", runtime="codex", mode="review")
        w.wait(lambda: codex_received(log, "turn/start"), "the reviewer's turn")
        [rthread] = codex_received(log, "thread/start")
        [rturn] = codex_received(log, "turn/start")
        assert rthread["sandbox"] == "read-only"
        assert rturn["sandboxPolicy"]["type"] == "readOnly"
        assert rturn["approvalPolicy"] == "on-request"
        assert w.manager._spec(w.run_row(rv["id"])).full_access is False
        w.record("5 a reviewer keeps read-only and on-request",
                 thread=rthread["sandbox"], turn=rturn["sandboxPolicy"]["type"],
                 approval=rturn["approvalPolicy"])  # fmt: skip

        # 6. a Pair author on app ignores full access; a composed agent's
        # push is still 031's deny
        author = w.start_pair_author("Pair author on app")
        assert w.manager._spec(w.run_row(author["id"])).full_access is False
        assert w.claude_client(author["id"]).options.sandbox is not None
        composed = w.start_on(COMPOSED, "app")
        c_spec = w.manager._spec(w.run_row(composed["id"]))
        assert c_spec.compose_child and c_spec.full_access
        push = w.can_use_tool(composed["id"], "Bash", {"command": "git push origin x"})
        assert outcome(push) == ["deny", AGENTS_NEVER_PUBLISH]
        w.record("6 Pair ignores full access; a composed agent never publishes",
                 pair_full_access=False, composed_push=outcome(push))  # fmt: skip

        # 7. lib (full_access: false, yolo): exactly today's yolo
        lb = w.start_on("Builder on lib", "lib")
        l_opts = w.claude_client(lb["id"]).options
        assert l_opts.sandbox is not None and l_opts.sandbox["enabled"] is True
        assert w.manager._spec(w.run_row(lb["id"])).full_access is False
        outside = w.can_use_tool(lb["id"], "Write", {"file_path": "/etc/x"})
        assert outcome(outside) == ["deny", DENY_YOLO_OUTSIDE]
        web = w.can_use_tool(lb["id"], "WebFetch", {"url": "https://x"})
        assert web.behavior == "deny"
        assert w.run_events(lb["id"], "run.runtime.full_access") == []
        assert w.questions(lb["id"]) == []
        w.record("7 lib (full_access: false): today's yolo, sandboxed",
                 outside=outcome(outside), web=web.behavior)  # fmt: skip

        # 8. Codex builder on app: dangerFullAccess, approvals off, the env
        # passed through; with connectors, approvals stay on (the reviewer
        # gives its one Codex account back first)
        w.call(w.manager.stop, rv["id"])
        cx = w.start_on("Codex builder on app", "app", runtime="codex")
        w.wait(lambda: len(codex_received(log, "turn/start")) == 2, "app's turn")
        thread = codex_received(log, "thread/start")[-1]
        turn = codex_received(log, "turn/start")[-1]
        assert thread["sandbox"] == "danger-full-access"
        assert thread["approvalPolicy"] == "never"
        assert turn["sandboxPolicy"] == {"type": "dangerFullAccess"}
        assert turn["approvalPolicy"] == "never"
        cenv = w.codex_env(cx["id"])
        cfacts = {
            "SSH_AUTH_SOCK": cenv.get("SSH_AUTH_SOCK") == SSH_SOCK,
            # agents gh: C0's fallback (no gh until the Codex hook is
            # proven): the operator's token is dropped, not passed through
            "no GH_TOKEN": "GH_TOKEN" not in cenv and GH_TOKEN not in cenv.values(),
            "HOME": cenv.get("HOME") == str(Path.home()),
            "no model key": "ANTHROPIC_API_KEY" not in cenv,
            "CODEX_HOME is the account": cenv.get("CODEX_HOME")
            == str(w.account_dir(cx["id"])),
        }
        assert all(cfacts.values()), cfacts
        cspec = w.manager._spec(w.run_row(cx["id"]))
        assert codex_rt.approval_for(cspec) == "never"
        with_conn = dataclasses.replace(cspec, connectors=("Linear",))
        assert codex_rt.approval_for(with_conn) == "on-request"
        w.record(
            "8 Codex builder: dangerFullAccess, approvals off, env passed through;"
            " connectors keep approvals on",
            thread=[thread["sandbox"], thread["approvalPolicy"]],
            turn=[turn["sandboxPolicy"], turn["approvalPolicy"]],
            env=cfacts,
            with_connectors=codex_rt.approval_for(with_conn),
        )

        # 9. a full-access build run's planner-side policy cannot ask the
        # operator about an edit (read-only deny stays a deny)
        ro = w.can_use_tool(prun["id"], "Write", {"file_path": "/etc/x"})
        assert outcome(ro) == ["deny", DENY_EDIT]
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
