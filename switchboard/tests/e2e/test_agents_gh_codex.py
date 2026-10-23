"""Agents get gh on Codex (D6): the credential through the thread, gh
escapes decided by the guard, composed read agents, and the full-access
builder's hook behind C0's switch.

The specs come from the real RunManager on GhWorld's `app` (full access);
each escape table runs the REAL CodexRuntime against the scripted
app-server (`codex_probe`), with that spec's gh.

C0 (spike, 2026-10-23, codex-cli 0.159.3): a thread `config.hooks` table is
accepted by thread/start, but neither hooks/list nor config/read shows it
and no turn could prove a deny (the account is cooling down): the switch
stays on (core/agent_gh.CODEX_HOOKS_PROVEN False), so a full-access Codex
builder gets no gh. Both states are tested.

Failure modes written down before the code:
1. the credential reaches the app-server's own env, or not the thread's
   commands, or a run without gh gets it;
2. an escaped whole-line gh read is asked (or declined), or one that also
   redirects, chains, tees or pipes into xargs is accepted (it would run
   outside the sandbox), or `gh auth token` / a hosts.yml read is accepted;
3. a builder's escaped `git push` or `gh pr merge` is accepted or asked
   (a non-compose run: Core publishes);
4. a composed read agent keeps approvals `never` (its gh escapes never
   arrive) or gets anything but gh reads accepted (the rest is asked);
5. the full-access builder gets gh while the switch is on (no hook proven),
   keeps the operator's GH_TOKEN, or gets no hook once the switch is off;
6. the hook allows a push, a PR create or a token read, or denies a read.
"""

import asyncio
import dataclasses
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from switchboard import config as config_mod
from switchboard.core import agent_gh
from switchboard.runtimes import codex as codex_rt
from switchboard.runtimes.policy import CORE_PUBLISHES, GH_SECRET
from tests.e2e.fa_harness import GH_TOKEN
from tests.e2e.gh_harness import GhWorld
from tests.e2e.m4_harness import codex_received, codex_script

ARTIFACT = "agents_gh_codex"


def probe(w: GhWorld, spec, steps: list[dict], name: str) -> SimpleNamespace:
    """The REAL CodexRuntime against the scripted app-server, opened with
    `spec`'s gh and role on the probe's own paths: what it sent, its
    replies, the questions and runtime events its callbacks saw."""
    from tests.test_codex_runtime import Callbacks, make, settle

    class Probe(Callbacks):
        async def record_runtime_event(self, run_id: str, kind: str, data: dict):
            self.events.append(("runtime_event", kind, data))

        async def gh_write_check(self, run_id: str, command: str):
            return None

    base = w.tmp / "codex_probe" / name
    base.mkdir(parents=True, exist_ok=True)
    script = {"turns": [[*steps, {"complete": {"status": "completed"}}]]}
    fake, rt, _, probe_spec = make(base, script)
    cb = Probe()
    cb.answers = [{"allow": False} for _ in steps]  # the operator says no
    rt.callbacks = cb
    probe_spec = dataclasses.replace(
        probe_spec, capability=spec.capability, gh=spec.gh,
        compose_child=spec.compose_child, yolo=False, helper=spec.helper,
    )  # fmt: skip

    async def go() -> None:
        await rt.start(probe_spec, "go")
        await settle(cb, "finished")
        await rt.close(probe_spec.run_id)

    asyncio.run(go())
    [start] = fake.received("thread/start")
    turns = fake.received("turn/start")
    replies = {
        r["reply"]: (r["message"].get("result") or {}).get("decision", "error")
        for r in fake.records()
        if "reply" in r
    }
    return SimpleNamespace(
        start=start, turn=turns[0] if turns else {}, replies=replies,
        questions=cb.kinds("question"), messages=cb.kinds("message"),
        events=[e for e in cb.events if e[0] == "runtime_event"],
    )  # fmt: skip


def escapes(rows: list[tuple[str, dict]]) -> list[dict]:
    out = []
    for i, (name, params) in enumerate(rows):
        out.append(
            {
                "request": "item/commandExecution/requestApproval",
                "name": name,
                "params": {"itemId": f"c{i}", "cwd": "$cwd", **params},
            }
        )
    return out


def test_agents_gh_codex(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(config_mod, "MACOS", True)
    w = GhWorld(tmp_path, monkeypatch)
    log = codex_script(w, {"turns": []})
    w.compose_titles.add("Composed Codex read agent on app")
    w.start()
    try:
        # 1. a Codex reviewer on app: read; the credential in the thread's
        # shell policy only
        rv = w.start_on("Codex reviewer on app", "app", runtime="codex", mode="review")
        w.wait(lambda: codex_received(log, "turn/start"), "the reviewer's turn")
        [thread] = codex_received(log, "thread/start")
        policy = thread["config"]["shell_environment_policy"]["set"]
        rspec = w.spec(rv["id"])
        assert w.gh_of(rv["id"]) == ["read", None]
        cenv = w.codex_env(rv["id"])
        facts = {
            "thread GH_CONFIG_DIR": policy.get("GH_CONFIG_DIR") == str(w.gh_dir),
            "thread GH_TOKEN blank": policy.get("GH_TOKEN") == "",
            "thread no prompts": policy.get("GH_PROMPT_DISABLED") == "1",
            "process env clean": not {"GH_CONFIG_DIR", "GH_TOKEN"} & set(cenv),
            "approvals": codex_rt.approval_for(rspec),
        }
        assert facts == {
            "thread GH_CONFIG_DIR": True, "thread GH_TOKEN blank": True,
            "thread no prompts": True, "process env clean": True,
            "approvals": "on-request",
        }, facts  # fmt: skip
        w.call(w.manager.stop, rv["id"])
        w.record("1 a Codex reviewer: read, the credential through the thread",
                 facts=facts)  # fmt: skip

        # 2. the reviewer's escapes: whole-line gh reads accepted unasked
        gh = w.gh_dir
        rows = [
            ("view", {"command": "gh pr view 5 --comments"}),
            ("wrapped", {"command": "bash -lc 'gh pr view 5 --comments'"}),
            ("jq", {"command": "gh api repos/octo/app/pulls/5/reviews | jq .[].body"}),
            ("log tail", {"command": "gh run view 12 --log-failed | tail -200"}),
            ("network", {"command": "gh pr view 5",
                         "networkApprovalContext": {"host": "api.github.com"}}),
            ("redirect", {"command": "gh pr view 5 > /tmp/x"}),
            ("chained", {"command": "gh pr view 5; rm x"}),
            ("and", {"command": "gh pr view 5 && cat notes.txt"}),
            ("tee", {"command": "gh pr view 5 | tee out.txt"}),
            ("xargs", {"command": "gh pr view 5 | xargs echo"}),
            ("jq file", {"command": "gh pr view 5 --json body | jq . extra.json"}),
            ("token", {"command": "gh auth token"}),
            ("hosts", {"command": f"cat {gh}/hosts.yml"}),
            ("write", {"command": "gh pr comment 5 -b hi"}),
            ("stranger", {"command": "gh api repos/stranger/x/pulls"}),
            ("not gh", {"command": "curl https://example.com"}),
        ]  # fmt: skip
        got = probe(w, rspec, escapes(rows), "reviewer")
        accepted = sorted(k for k, v in got.replies.items() if v == "accept")
        assert accepted == ["jq", "log tail", "network", "view", "wrapped"], got.replies
        assert got.replies["not gh"] == "decline"  # today's: the operator was asked
        asked = [q[2]["input"]["command"] for q in got.questions]
        assert asked == ["curl https://example.com"], asked  # only the non-gh one
        assert any(GH_SECRET in m[1] for m in got.messages)
        w.record("2 a Codex reviewer's escapes: whole-line gh reads only",
                 replies=got.replies, asked=asked)  # fmt: skip

        # 3. a builder's escaped publish, on a run without gh (Core
        # publishes for every non-Pair run)
        plain = dataclasses.replace(rspec, capability="build", gh=None)
        pub = probe(w, plain, escapes([
            ("push", {"command": "git push origin HEAD:refs/heads/x"}),
            ("force", {"command": "bash -lc 'git push --force origin x'"}),
            ("merge", {"command": "gh pr merge 7 --squash"}),
            ("create", {"command": "gh pr create --fill"}),
        ]), "publish")  # fmt: skip
        assert set(pub.replies.values()) == {"decline"}, pub.replies
        assert pub.questions == []
        assert sum(CORE_PUBLISHES in m[1] for m in pub.messages) == 4
        refused = [e for e in pub.events if e[1] == "run.runtime.publish_refused"]
        assert len(refused) == 4
        w.record("3 a builder's escaped publish: declined, Core publishes",
                 replies=pub.replies, refused=len(refused))  # fmt: skip

        # 4. a composed read agent: on-request, only gh reads accepted
        cr = w.start_on("Composed Codex read agent on app", "app", runtime="codex",
                        mode="review")  # fmt: skip
        cspec = w.spec(cr["id"])
        w.call(w.manager.stop, cr["id"])
        assert cspec.compose_child and w.gh_of(cr["id"]) == ["read", None]
        assert codex_rt.approval_for(cspec) == "on-request"
        assert codex_rt.approval_for(dataclasses.replace(cspec, gh=None)) == "never"
        comp = probe(w, cspec, escapes([
            ("view", {"command": "gh pr view 5 --comments"}),
            ("curl", {"command": "curl https://example.com"}),
            ("redirect", {"command": "gh pr view 5 > /tmp/x"}),
        ]), "composed")  # fmt: skip
        assert comp.replies == {"view": "accept", "curl": "decline",
                                "redirect": "decline"}, comp.replies  # fmt: skip
        assert comp.questions == [] and comp.turn["approvalPolicy"] == "on-request"
        w.record("4 a composed read agent: on-request, gh reads accepted only",
                 replies=comp.replies,
                 approval=comp.turn["approvalPolicy"])  # fmt: skip

        # 5. the full-access Codex builder: C0's switch is on, no gh
        assert agent_gh.CODEX_HOOKS_PROVEN is False
        n = len(codex_received(log, "thread/start"))
        cx = w.start_on("Codex builder on app", "app", runtime="codex")
        w.wait(lambda: len(codex_received(log, "thread/start")) > n, "the builder")
        bthread = codex_received(log, "thread/start")[-1]
        bspec = w.spec(cx["id"])
        benv = w.codex_env(cx["id"])
        bset = bthread["config"]["shell_environment_policy"]["set"]
        off = {
            "spec.gh": bspec.gh, "fallback": bspec.gh_fallback,
            "hooks": "hooks" in bthread["config"],
            "process GH_TOKEN": benv.get("GH_TOKEN") == GH_TOKEN,
            "thread GH_TOKEN blank": bset.get("GH_TOKEN") == "",
            "thread GH_CONFIG_DIR": "GH_CONFIG_DIR" in bset,
            "event": w.run_events(cx["id"], agent_gh.ACCESS_EVENT),
        }  # fmt: skip
        assert off == {
            "spec.gh": None, "fallback": True, "hooks": False,
            "process GH_TOKEN": False, "thread GH_TOKEN blank": True,
            "thread GH_CONFIG_DIR": False,
            "event": [{"level": None, "login_source": None, "own_pr": None,
                       "off": "codex hooks unavailable"}],
        }, off  # fmt: skip
        w.call(w.manager.stop, cx["id"])
        w.record("5 C0's switch on: a full-access Codex builder has no gh",
                 builder={k: v for k, v in off.items() if k != "spec.gh"})  # fmt: skip

        # 5b. once the hook is proven (the switch off): the hook is on the
        # thread, its context in the account dir
        monkeypatch.setattr(agent_gh, "CODEX_HOOKS_PROVEN", True)
        n = len(codex_received(log, "thread/start"))
        cx2 = w.start_on("Codex builder on app (hooks proven)", "app", runtime="codex")
        w.wait(lambda: len(codex_received(log, "thread/start")) > n, "builder 2")
        hthread = codex_received(log, "thread/start")[-1]
        hspec = w.spec(cx2["id"])
        hooks = hthread["config"].get("hooks") or {}
        [matcher] = hooks["PreToolUse"]
        ctx = codex_rt.gh_hook_context(hspec)
        on = {
            "gh": w.gh_of(cx2["id"]), "matcher": matcher["matcher"],
            "hook runs gh_hook": codex_rt.GH_HOOK_MODULE
            in matcher["hooks"][0]["command"],
            "context written": ctx.exists(),
            "context outside the worktree": not ctx.is_relative_to(hspec.cwd),
            "thread GH_CONFIG_DIR": hthread["config"]["shell_environment_policy"][
                "set"].get("GH_CONFIG_DIR") == str(w.gh_dir),
        }  # fmt: skip
        assert on == {
            "gh": ["act", None], "matcher": "shell", "hook runs gh_hook": True,
            "context written": True, "context outside the worktree": True,
            "thread GH_CONFIG_DIR": True,
        }, on  # fmt: skip
        w.call(w.manager.stop, cx2["id"])
        monkeypatch.setattr(agent_gh, "CODEX_HOOKS_PROVEN", False)
        w.record("5b the switch off: the gh hook on the thread", builder=on)
    finally:
        w.stop()

    # 6. the hook itself, as Codex runs it (a subprocess, the event on stdin)
    hook = hook_table(tmp_path, w.gh_dir)
    assert hook == {
        "git push --force": [2, "core publishes"],
        "git push (argv)": [2, "core publishes"],
        "bash -lc git push": [2, "core publishes"],
        "gh pr create": [2, "core publishes"],
        "cat <gh dir>/hosts.yml": [2, "gh secret"],
        "gh pr view 5": [0, ""],
        "gh pr comment 7 (own)": [0, ""],
        "gh pr comment 8": [2, "gh guard"],
        "no context": [2, "gh hook"],
    }, hook
    audit = (tmp_path / "hook" / "ctx.audit").read_text().splitlines()
    assert [json.loads(x)["verdict"] for x in audit] == ["allowed"]
    w.record("6 the gh hook: denies publishes and token reads, allows reads",
             hook=hook, audit=len(audit))  # fmt: skip
    w.write_artifact(ARTIFACT)


def hook_table(tmp_path: Path, gh_dir: Path) -> dict[str, list]:
    wt = tmp_path / "hook" / "wt"
    wt.mkdir(parents=True)
    cred = agent_gh.ConfigDirCredential(gh_dir)
    access = agent_gh.GhAccess(
        "act", "octo/app", ("octo/app",), agent_gh.OwnPr("octo/app", 7, "sb/t_x"),
        cred, cred.allow_read(),
    )  # fmt: skip
    ctx = tmp_path / "hook" / "ctx.json"
    ctx.write_text(json.dumps({**access.to_json(), "cwd": str(wt)}))
    rows = {
        "git push --force": ["git push --force origin x"],
        "git push (argv)": ["git", "push", "origin", "HEAD:refs/heads/x"],
        "bash -lc git push": ["bash", "-lc", "git push origin x"],
        "gh pr create": "gh pr create --fill",
        "cat <gh dir>/hosts.yml": f"cat {gh_dir}/hosts.yml",
        "gh pr view 5": ["gh", "pr", "view", "5"],
        "gh pr comment 7 (own)": "gh pr comment 7 -R octo/app -b 'on it'",
        "gh pr comment 8": "gh pr comment 8 -b x",
    }
    out = {}
    for name, command in {**rows, "no context": "gh pr view 5"}.items():
        event = {"hook_event_name": "PreToolUse", "tool_name": "shell",
                 "tool_input": {"command": command}}  # fmt: skip
        path = ctx if name != "no context" else tmp_path / "hook" / "missing.json"
        res = subprocess.run(
            [sys.executable, "-I", "-m", codex_rt.GH_HOOK_MODULE, str(path)],
            input=json.dumps(event), capture_output=True, text=True, timeout=60,
        )  # fmt: skip
        reason = ""
        if res.returncode:
            decided = json.loads(res.stdout)["hookSpecificOutput"]
            assert decided["permissionDecision"] == "deny"
            reason = decided["permissionDecisionReason"]
            assert reason in res.stderr
        out[name] = [res.returncode, short(reason)]
    return out


def short(reason: str) -> str:
    if reason == CORE_PUBLISHES:
        return "core publishes"
    if reason == GH_SECRET:
        return "gh secret"
    return reason.split(":", 1)[0] if reason else ""
