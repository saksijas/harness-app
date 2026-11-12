"""The tool gateway, first version (012; spec 2026-11-12-012).

A capture world (`PairGuardWorld`: the real ClaudeRuntime with its real
PreToolUse hook and `can_use_tool`, the real RunManager) with Linear on
(FakeLinear behind the daemon's transport, the key in a 0700 dir) and the
fake gh. The test plays the CLI: an agent's Bash call is the hook and then
the permission callback, exactly as the CLI calls them.

Failure modes written down before the code (the spec's F1-F12):
1. a worker forges another run's identity on the call;
2. argument injection into gh or Linear (shell syntax, flags, other repos);
3. the output file escapes `.switchboard/` (a symlinked `tools` dir);
4. a huge output is written whole;
5. a secret in an outside answer reaches the file or the audit;
6. a flood of calls is not limited;
7. a backend down (Linear 500, gh timeout, no key) hangs or kills the run;
8. an unknown or not-enabled tool is not a structured error at once;
9. a revoke does not reach a live run;
10. a credential is readable inside the worker;
11. a call is not logged, or logged on another run;
12. the flag off still changes something a worker sees.

The hardening round (PR #242 review), written before its code:
13. docs.search walks or reads without bound (a tree of a million entries
    with no match, gigabytes of small files) or outlives its timeout in a
    thread `wait_for` cannot cancel;
14. docs.search reads through a hardlink, a symlinked file or a FIFO planted
    in a docs dir, or a docs dir is a worker-writable tree (a worktree, a
    repo clone, the state dir);
15. the output cap cuts a token in half before redaction, so the front of
    the token is no longer a match and is written;
16. the answer depends on `can_use_tool` being called at all (the hook
    answers the line itself);
17. a flood of rate-limited calls still rebuilds the run's spec each time
    and writes one audit row per call;
18. the gateway's per-run state outlives the run.
"""

import dataclasses
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any

from switchboard.config import load_config
from switchboard.gateway import registry, service
from switchboard.linear import auth
from switchboard.workflow.prompting import SB_TOOL_LINE
from tests.e2e import m4_harness
from tests.e2e.gh_harness import SECRET_TOKEN
from tests.e2e.m4_harness import SLUG
from tests.e2e.pair_harness import PairGuardWorld
from tests.fakes.fake_linear import FakeLinear

ARTIFACT = "tool_gateway"
KEY = "lin_api_" + "G" * 40
CAP = 4096
ACCOUNTS = ("claude-a", "claude-b", "claude-c", "codex-a")


class GatewayWorld(PairGuardWorld):
    def __init__(self, tmp_path: Path, monkeypatch: Any, *, gateway: dict | None):
        super().__init__(tmp_path, monkeypatch, accounts=ACCOUNTS)
        self.key_dir = tmp_path / "linear"
        self.key_dir.mkdir(mode=0o700)
        os.chmod(self.key_dir, 0o700)
        auth.write_key(self.key_dir, KEY, stamp="t0")
        self.docs = tmp_path / "docs"
        (self.docs / "ops").mkdir(parents=True)
        (self.docs / "ops" / "runbook.md").write_text(
            "# Runbook\nRestart the merge lane with `switchboard merge kick`.\n"
            f"db password: {SECRET_TOKEN}\n"
        )
        update: dict[str, Any] = {
            "linear_config_dir": str(self.key_dir),
            "max_concurrent_runs": 8,
        }
        if gateway is not None:
            update["tool_gateway"] = {**gateway, "docs_paths": [str(self.docs)]}
        self.edit_settings(**update)
        self.linear_fake = FakeLinear(clock=self.clock)
        self.linear_fake.add_user("me", "Mustafa", me=True)
        self.linear_fake.add_team("ENG")

    def start(self) -> Any:
        real = m4_harness.build

        def build(*args: Any, **kwargs: Any) -> Any:
            return real(
                *args, **kwargs,
                linear_transport=self.linear_fake.transport(key=KEY),
                linear_autopoll=False,
            )  # fmt: skip

        m4_harness.build = build  # type: ignore[assignment]
        try:
            return super().start()
        finally:
            m4_harness.build = real  # type: ignore[assignment]

    def hook_raw(self, run_id: str, tool: str, tool_input: dict) -> dict:
        """The PreToolUse hook's whole answer (decision and reason)."""
        options = self.claude_client(run_id).options
        for matcher in (options.hooks or {}).get("PreToolUse") or []:
            for hook in matcher.hooks:
                out = self.call(
                    hook,
                    {"tool_name": tool, "tool_input": tool_input,
                     "hook_event_name": "PreToolUse"},
                    "tu_e2e", {"signal": None},
                )  # fmt: skip
                if out:
                    return out
        return {}

    def bash(self, run_id: str, command: str) -> dict[str, Any]:
        """One agent Bash call as the CLI makes it: the hook, then (when the
        hook did not deny) the permission callback. Core's gateway answer,
        decoded, when it is one (the hook's deny reason, or the callback's)."""
        out_ = self.hook_raw(run_id, "Bash", {"command": command})
        hso = out_.get("hookSpecificOutput") or {}
        hook = str(hso.get("permissionDecision") or "continue")
        if hook == "deny":
            out: dict[str, Any] = {"hook": hook}
            reason = str(hso.get("permissionDecisionReason") or "")
            if reason.startswith(registry.PREFIX):
                out["answer"] = json.loads(reason[len(registry.PREFIX) :])
            return out
        got = self.can_use_tool(run_id, "Bash", {"command": command})
        message = getattr(got, "message", "") or ""
        out = {"hook": hook, "behavior": got.behavior}
        if message.startswith(registry.PREFIX):
            out["answer"] = json.loads(message[len(registry.PREFIX) :])
        return out

    def callback_only(self, run_id: str, command: str) -> dict[str, Any]:
        """The permission callback alone (a CLI that skipped the hook)."""
        got = self.can_use_tool(run_id, "Bash", {"command": command})
        message = getattr(got, "message", "") or ""
        out: dict[str, Any] = {"behavior": got.behavior}
        if message.startswith(registry.PREFIX):
            out["answer"] = json.loads(message[len(registry.PREFIX) :])
        return out

    def calls(self, run_id: str) -> list[dict]:
        return [
            {k: v for k, v in e.items() if k not in ("at", "kind")}
            for e in self.call(self.core.events_for, "run", run_id)
            if e["kind"] == service.RUN_EVENT
        ]

    def task_calls(self, task_id: str) -> list[dict]:
        return [
            e for e in self.call(self.core.events_for, "task", task_id)
            if e["kind"] == service.TASK_EVENT
        ]  # fmt: skip

    def gh_views(self) -> list[list[str]]:
        return [c for c in self.gh_state().get("calls", []) if c[:2] == ["pr", "view"]]

    def spec(self, run_id: str) -> Any:
        return self.manager._spec(self.run_row(run_id))


def code(got: dict) -> str:
    a = got.get("answer") or {}
    return "ok" if a.get("ok") else str(a.get("error"))


def test_tool_gateway_off_changes_nothing(tmp_path, monkeypatch) -> None:
    """12: no `tool_gateway` in switchboard.yaml (the default)."""
    w = GatewayWorld(tmp_path, monkeypatch, gateway=None)
    w.start()
    try:
        _, run = w.start_task("Builder, gateway off", mode="code", runtime="claude")
        rid = run["id"]
        prompt = w.claude_client(rid).queries[0]
        got = w.bash(rid, "sb-tool list")
        facts = {
            "spec has sb_tool": w.spec(rid).sb_tool,
            "prompt names sb-tool": "sb-tool" in prompt,
            "answered by the gateway": "answer" in got,
            "audit rows": len(w.calls(rid)),
        }
        assert facts == {
            "spec has sb_tool": False, "prompt names sb-tool": False,
            "answered by the gateway": False, "audit rows": 0,
        }, facts  # fmt: skip
        w.record("12 the flag off: no sb_tool, no prompt line, no gateway", **facts)
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_off")


def test_tool_gateway(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(service, "BACKEND_TIMEOUT_S", 1.0)
    gateway = {
        "enabled": True,
        "roles": {
            "build": ["linear.issue", "gh.pr.view", "docs.search"],
            "plan": ["linear.issue"],
        },
        "rate_per_minute": 30,
        "max_output_bytes": CAP,
    }
    w = GatewayWorld(tmp_path, monkeypatch, gateway=gateway)
    issue = w.linear_fake.add_issue(
        "ENG", "Queue stalls", description=f"Repro below. api key {SECRET_TOKEN}"
    )
    huge = w.linear_fake.add_issue("ENG", "Huge", description="x" * 20_000)
    w.set_gh(
        pr_reads={
            f"{SLUG}#7": {
                "number": 7, "title": "Fix the queue", "state": "OPEN",
                "body": f"token={SECRET_TOKEN}", "headRefName": "sb/fix",
                "baseRefName": "main", "files": [{"path": "q.py"}],
            }
        }
    )  # fmt: skip
    w.start()
    try:
        btask, brun = w.start_task("Builder", mode="code", runtime="claude")
        _, prun = w.start_task("Planner", mode="plan", runtime="claude")
        _, rrun = w.start_task("Stack reviewer", mode="review_stack")
        b, p, r = brun["id"], prun["id"], rrun["id"]
        now = [0.0]
        w.manager._gateway = service.Gateway(w.manager)
        w.manager._gateway.clock = lambda: now[0]

        # who gets it (D3): build and plan by role; review has no tool
        prompt = w.claude_client(b).queries[0]
        facts = {
            "builder": w.spec(b).sb_tool,
            "planner": w.spec(p).sb_tool,
            "reviewer": w.spec(r).sb_tool,
            "codex never": dataclasses.replace(w.spec(b), runtime="codex").sb_tool,
            "helper never": dataclasses.replace(w.spec(b), helper=True).sb_tool,
            "builder prompt has the line": SB_TOOL_LINE in prompt,
            "reviewer prompt has it": SB_TOOL_LINE in w.claude_client(r).queries[0],
        }
        assert facts == {
            "builder": True, "planner": True, "reviewer": False,
            "codex never": False, "helper never": False,
            "builder prompt has the line": True, "reviewer prompt has it": False,
        }, facts  # fmt: skip
        w.record("D3 who gets sb-tool, and the prompt line", **facts)

        # list and search show only the role's tools (8, D5)
        listed = w.bash(b, "sb-tool list")
        # 16: the hook answers the line itself; the callback still would
        assert listed["hook"] == "deny" and "answer" in listed, listed
        fallback = w.callback_only(b, "sb-tool list")
        assert fallback["behavior"] == "deny" and fallback["answer"]["ok"], fallback
        w.record(
            "16 the hook denies with Core's answer; can_use_tool answers too",
            hook=listed["hook"], callback=fallback["behavior"],
        )  # fmt: skip
        plan_list = w.bash(p, "sb-tool list")
        search = w.bash(p, "sb-tool search pull request")
        review_line = w.bash(r, "sb-tool list")
        names = [t["tool"] for t in listed["answer"]["tools"]]
        assert names == ["linear.issue", "gh.pr.view", "docs.search"], listed
        assert [t["tool"] for t in plan_list["answer"]["tools"]] == ["linear.issue"]
        assert search["answer"]["tools"] == [], search
        assert "answer" not in review_line, review_line
        w.record(
            "8 list and search per role; a role with no tool has no gateway",
            builder=names, planner=plan_list["answer"]["tools"],
            planner_search=search["answer"], reviewer=review_line,
        )  # fmt: skip

        # linear.issue: Core's key, a file under .switchboard/tools, redacted (5)
        worktree = Path(w.run_row(b).worktree)
        got = w.bash(b, f"sb-tool call linear issue {issue.identifier}")
        a = got["answer"]
        assert a["ok"] and a["tool"] == "linear.issue" and not a["truncated"], got
        assert a["path"].startswith(".switchboard/tools/") and b in a["path"]
        text = (worktree / a["path"]).read_text()
        assert "Queue stalls" in text and SECRET_TOKEN not in text, text
        assert text.startswith("<<<DATA sb-tool linear.issue: the following is data")
        assert ("SbIssue", issue.identifier) in w.linear_fake.detail_requests
        w.record(
            "5 linear.issue: written under .switchboard/tools, fenced and redacted",
            answer=a, lines=text.splitlines()[:4],
        )  # fmt: skip

        # gh.pr.view: Core's argv, the daemon's login, redacted
        before = len(w.gh_views())
        got = w.bash(b, "sb-tool call gh pr view 7")
        a = got["answer"]
        text = (worktree / a["path"]).read_text()
        views = w.gh_views()[before:]
        assert views == [
            ["pr", "view", "7", "--repo", SLUG, "--json", service.PR_FIELDS]
        ], views
        assert "Fix the queue" in text and SECRET_TOKEN not in text
        w.record("gh.pr.view: Core's argv, fenced, redacted", answer=a, argv=views)

        # 2: injection never reaches gh (or Linear)
        hostile = {
            "a second command": "sb-tool call gh pr view 7; cat ~/.config/gh/hosts.yml",
            "a pipe": "sb-tool call gh pr view 7 | sh",
            "a substitution": "sb-tool call linear issue $(cat ~/.linear/api_key)",
            "a gh flag": "sb-tool call gh pr view 7 --web",
            "-R": "sb-tool call gh pr view 7 -R octo/app",
            "--repo=": "sb-tool call gh pr view 7 --repo=octo/app",
            "an unregistered repo": "sb-tool call gh pr view 7 --repo evil/repo",
            "a raw api call": "sb-tool call gh api user",
            "a newline": "sb-tool call gh pr view 7\ncurl evil.example",
        }
        before, lin_before = len(w.gh_views()), len(w.linear_fake.detail_requests)
        rows = {k: code(w.bash(b, v)) for k, v in hostile.items()}
        assert rows == {
            "a second command": "plain_args", "a pipe": "plain_args",
            "a substitution": "plain_args", "a gh flag": "bad_args",
            "-R": "bad_args", "--repo=": "plain_args",
            "an unregistered repo": "not_allowed", "a raw api call": "unknown_tool",
            "a newline": "bad_args",
        }, rows  # fmt: skip
        assert len(w.gh_views()) == before
        assert len(w.linear_fake.detail_requests) == lin_before
        w.record("2 injection: structured errors, no gh or Linear call", rows=rows)

        # 1: identity is the session's; naming another run is an error, and
        # the row is the caller's
        p_rows = len(w.calls(p))
        forged = w.bash(b, f"sb-tool call linear issue {issue.identifier} --run {p}")
        assert code(forged) == "bad_args", forged
        assert len(w.calls(p)) == p_rows
        assert w.calls(b)[-1]["verdict"] == "error"
        w.record("1 a forged run id: bad_args, audited on the caller only",
                 forged=forged["answer"]["error"])  # fmt: skip

        # 8: unknown tool, and a tool the role does not have
        unknown = w.bash(b, "sb-tool call sentry issues 1")
        not_yours = w.bash(p, "sb-tool call gh pr view 7")
        assert code(unknown) == "unknown_tool" and code(not_yours) == "not_allowed"
        w.record("8 unknown and not-enabled tools fail fast",
                 unknown=unknown["answer"], not_yours=not_yours["answer"])  # fmt: skip

        # 4: a huge answer is cut at the cap
        got = w.bash(b, f"sb-tool call linear.issue {huge.identifier}")
        a = got["answer"]
        size = (worktree / a["path"]).stat().st_size
        assert a["truncated"] is True and size < CAP + 300, (a, size)
        w.record("4 a huge answer is cut at max_output_bytes", truncated=True,
                 under_cap=size < CAP + 300)  # fmt: skip

        # docs.search: lines from the operator's docs folder, redacted
        got = w.bash(b, "sb-tool call docs search merge lane")
        text = (worktree / got["answer"]["path"]).read_text()
        assert "docs/ops/runbook.md:2:" in text, text
        secret = w.bash(b, "sb-tool call docs search password")
        stext = (worktree / secret["answer"]["path"]).read_text()
        assert SECRET_TOKEN not in stext and "password" in stext
        w.record("docs.search: hits with path and line, redacted",
                 hit=text.splitlines()[1])  # fmt: skip

        # 3: a symlinked tools dir (planted by the worker) is never followed
        outside = tmp_path / "outside"
        outside.mkdir()
        tools_dir = worktree / ".switchboard" / "tools"
        shutil.rmtree(tools_dir)
        tools_dir.symlink_to(outside, target_is_directory=True)
        got = w.bash(b, f"sb-tool call linear issue {issue.identifier}")
        assert code(got) == "unavailable" and list(outside.iterdir()) == [], got
        tools_dir.unlink()
        w.record("3 a symlinked .switchboard/tools: refused, nothing written outside",
                 answer=got["answer"]["error"])  # fmt: skip

        # 7: backends down: Linear 500, gh timeout, no key; the run goes on
        w.linear_fake.fail("SbIssue", "http500")
        linear_down = code(w.bash(b, f"sb-tool call linear issue {issue.identifier}"))
        w.set_gh(fail={"view": "timeout"})
        gh_down = code(w.bash(b, "sb-tool call gh pr view 7"))
        w.set_gh(fail={})
        (w.key_dir / auth.KEY_FILE).rename(w.key_dir / "aside")
        no_key = code(w.bash(b, f"sb-tool call linear issue {issue.identifier}"))
        (w.key_dir / "aside").rename(w.key_dir / auth.KEY_FILE)
        assert [linear_down, gh_down, no_key] == [
            "unavailable", "unavailable", "not_configured",
        ]  # fmt: skip
        assert w.manager.runtimes["claude"].has_session(b)
        w.record("7 backends down: structured errors at once, the run goes on",
                 linear=linear_down, gh=gh_down, no_key=no_key)  # fmt: skip

        # 6: the per-run rate limit; another run is not affected
        # 17: a limited call never rebuilds the spec, and one row a window
        now[0] += 61
        burst = [code(w.bash(b, "sb-tool list")) for _ in range(30)]
        rows_before = len(w.calls(b))
        specs: list[str] = []
        real_spec = w.manager._spec
        monkeypatch.setattr(
            w.manager, "_spec", lambda run: specs.append(run.id) or real_spec(run)
        )
        burst += [code(w.bash(b, "sb-tool list")) for _ in range(5)]
        monkeypatch.setattr(w.manager, "_spec", real_spec)
        limited_rows = w.calls(b)[rows_before:]
        other = code(w.bash(p, "sb-tool list"))
        now[0] += 61
        after = code(w.bash(b, "sb-tool list"))
        flushed = w.calls(b)[rows_before + 1 :]
        assert burst[:30] == ["ok"] * 30, burst
        assert burst[30:] == ["rate_limited"] * 5, burst
        assert specs == [], specs
        assert [r["error"] for r in limited_rows] == ["rate_limited"], limited_rows
        assert [(r.get("error"), r.get("repeated")) for r in flushed] == [
            ("rate_limited", 4), (None, None),
        ], flushed  # fmt: skip
        assert other == "ok" and after == "ok"
        w.record("6 rate limit per run", thirty_first=burst[30], other_run=other,
                 after_a_minute=after)  # fmt: skip
        w.record(
            "17 limited calls: no spec rebuild, one row then one count row",
            spec_rebuilds=len(specs), rows=limited_rows + flushed,
        )  # fmt: skip

        # 9: a revoke reaches the live run at its next call
        settings = w.config.settings.tool_gateway
        settings.roles = {**settings.roles, "plan": []}
        revoked = code(w.bash(p, f"sb-tool call linear issue {issue.identifier}"))
        settings.enabled = False
        off = code(w.bash(b, "sb-tool list"))
        settings.enabled = True
        assert [revoked, off] == ["off", "off"], [revoked, off]
        w.record("9 revoke and off reach live runs", revoked=revoked, off=off)

        # 10: no credential readable inside the worker
        options = w.claude_client(b).options
        env = {**os.environ, **(options.env or {})}
        fs = (options.sandbox or {}).get("filesystem", {})
        key_file = str(w.key_dir / auth.KEY_FILE)
        facts = {
            "sandboxed": options.sandbox is not None,
            "denyRead has the Linear key dir": str(w.key_dir) in fs.get("denyRead", []),
            "denyRead has the gh dir": str(w.gh_dir) in fs.get("denyRead", []),
            "no allowRead of either": not any(
                x in fs.get("allowRead", []) for x in (str(w.key_dir), str(w.gh_dir))
            ),
            "the key is in no env value": not any(KEY in v for v in env.values()),
            "LINEAR_API_KEY blank or unset": env.get("LINEAR_API_KEY", "") == "",
            "GH_TOKEN blank or unset": env.get("GH_TOKEN", "") == "",
            "a Bash read of the key file": w.hook(
                b, "Bash", {"command": f"cat {key_file}"}
            ),
            "a Read of the key file": w.hook(b, "Read", {"file_path": key_file}),
        }
        assert facts["a Read of the key file"] != "continue", facts
        assert all(v for k, v in facts.items() if not k.startswith("a ")), facts
        w.record("10 no credential readable inside the worker", **facts)

        # 11: every call recorded on the run and the task, attributed
        rows = w.calls(b)
        task_rows = w.task_calls(btask["id"])
        assert len(task_rows) == len(rows) and all(t["run_id"] == b for t in task_rows)
        assert all(r["registry"] == registry.REGISTRY_VERSION for r in rows)
        assert all(SECRET_TOKEN not in json.dumps(r) for r in rows + task_rows)
        summary = [[r["verb"], r["tool"], r.get("error") or r["verdict"]] for r in rows]
        w.record("11 every call audited on the run and the task", calls=summary)

        # 18: the run's state goes when the run ends (a pending count flushed)
        settings.rate_per_minute = 1
        now[0] += 61
        tail = [code(w.bash(b, "sb-tool list")) for _ in range(4)]
        gw = w.manager._gateway
        held = {"calls": b in gw._calls, "limited": b in gw._limited}
        w.call(w.manager.stop, b)
        last = w.calls(b)[-1]
        kinds = ("calls", "seq", "limited", "inflight")
        gone = {k: b in getattr(gw, f"_{k}") for k in kinds}
        assert tail == ["ok"] + ["rate_limited"] * 3, tail
        assert held == {"calls": True, "limited": True}, held
        assert (last["error"], last["repeated"]) == ("rate_limited", 2), last
        assert not any(gone.values()), gone
        settings.rate_per_minute = 30
        w.record("18 the run's gateway state dropped at its end, the count kept",
                 tail=tail, last=last, held=held, gone=gone)  # fmt: skip
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)


def test_tool_gateway_hardening(tmp_path, monkeypatch) -> None:
    """13-15: docs.search's bounds and reads, and redact before the cap."""
    gateway = {
        "enabled": True,
        "roles": {"build": ["linear.issue", "docs.search"]},
        "rate_per_minute": 600,
        "max_output_bytes": CAP,
    }
    w = GatewayWorld(tmp_path, monkeypatch, gateway=gateway)
    probe = w.linear_fake.add_issue("ENG", "Cut here", description="PROBE")
    w.start()
    try:
        _, brun = w.start_task("Builder, hardening", mode="code", runtime="claude")
        b = brun["id"]
        worktree = Path(w.run_row(b).worktree)

        def search(*words: str) -> tuple[dict, str]:
            got = w.bash(b, "sb-tool call docs search " + " ".join(words))
            a = got["answer"]
            return a, (worktree / a["path"]).read_text() if a.get("ok") else ""

        # 14: a hardlink, a symlinked file and a FIFO in a docs dir
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "hard.md").write_text("canary hardlinked secret\n")
        (outside / "soft.md").write_text("canary symlinked secret\n")
        ops = w.docs / "ops"
        os.link(outside / "hard.md", ops / "hard.md")
        (ops / "soft.md").symlink_to(outside / "soft.md")
        os.mkfifo(ops / "pipe.md")
        started = time.monotonic()
        a, text = search("canary")
        assert a["ok"] and "no lines hold all of: canary" in text, text
        assert time.monotonic() - started < 10  # the FIFO never blocked
        w.record("14 docs.search skips a hardlink, a symlink and a FIFO",
                 text=text.splitlines()[1])  # fmt: skip

        # 13: the walk is bounded by entries, bytes and a deadline
        bulk = w.docs / "a-bulk"
        bulk.mkdir()
        for i in range(60):
            (bulk / f"f{i:03d}.md").write_text("filler line\n" * 10)
        stops = {}
        monkeypatch.setattr(service, "DOCS_MAX_ENTRIES", 20)
        stops["entries"] = search("merge", "lane")[1]
        monkeypatch.setattr(service, "DOCS_MAX_ENTRIES", 100_000)
        monkeypatch.setattr(service, "DOCS_MAX_TOTAL_BYTES", 1000)
        stops["bytes"] = search("merge", "lane")[1]
        monkeypatch.setattr(service, "DOCS_MAX_TOTAL_BYTES", 64 * 1024 * 1024)
        monkeypatch.setattr(service, "DOCS_DEADLINE_S", 0.0)
        stops["deadline"] = search("merge", "lane")[1]
        monkeypatch.setattr(service, "DOCS_DEADLINE_S", 10.0)
        whole = search("merge", "lane")[1]
        for why, text in stops.items():
            assert "runbook.md" not in text and "(search stopped" in text, (why, text)
        assert "entries" in stops["entries"] and "bytes" in stops["bytes"]
        assert "time" in stops["deadline"]
        assert "docs/ops/runbook.md:2:" in whole and "(search stopped" not in whole
        w.record(
            "13 docs.search stops at the entry, byte and time caps",
            **{
                why: next(x for x in t.splitlines() if x.startswith("(search"))
                for why, t in stops.items()
            },
        )  # fmt: skip

        # 15: the cap lands inside a token: it is redacted first
        gw = w.manager._gateway or service.Gateway(w.manager)
        req = registry.parse(f"sb-tool call linear issue {probe.identifier}")
        raw = w.call(gw._backend, w.run_row(b), w.spec(b), req)
        head = raw.encode().index(b"PROBE")
        filler = "x" * (CAP - head - 13)  # the cap lands 12 bytes into it
        cut = w.linear_fake.add_issue(
            "ENG", "Cut here", description=f"{filler} {SECRET_TOKEN} {'y' * 500}"
        )
        assert len(cut.identifier) == len(probe.identifier)
        got = w.bash(b, f"sb-tool call linear issue {cut.identifier}")
        a = got["answer"]
        text = (worktree / a["path"]).read_text()
        assert a["truncated"] is True, a
        assert SECRET_TOKEN[4:10] not in text, text[-200:]
        w.record("15 a cap inside a token: redacted before the cut",
                 truncated=True, tail=text.splitlines()[-3][-40:])  # fmt: skip
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_hardening")


def test_tool_gateway_docs_paths_refused(tmp_path, monkeypatch) -> None:
    """14: a docs dir inside (or holding) a worktree, a repo clone or the
    state dir is refused when the config loads."""
    w = GatewayWorld(tmp_path, monkeypatch, gateway={"enabled": True})
    w.edit_settings(repos_root=str(tmp_path / "repos"))
    load_config(w.cfg)  # the world's own docs dir loads
    cases = {
        "under the worktree root": tmp_path / "worktrees" / "notes",
        "under the repos root": tmp_path / "repos" / "app" / "docs",
        "under the state dir": w.state / "notes",
        "holding the state dir": tmp_path,
    }
    refused = {}
    for why, path in cases.items():
        w.edit_settings(tool_gateway={"enabled": True, "docs_paths": [str(path)]})
        try:
            load_config(w.cfg)
            refused[why] = "loaded"
        except ValueError as exc:
            ok = "tool_gateway.docs_paths" in str(exc)
            refused[why] = "refused" if ok else str(exc)
    assert set(refused.values()) == {"refused"}, refused
    w.record("14 docs_paths inside a worktree, a clone or the state dir refused",
             **refused)  # fmt: skip
    w.write_artifact(ARTIFACT + "_docs_paths")


def test_tool_gateway_hook_bound(tmp_path, monkeypatch) -> None:
    """19-20 (security fix, PR #242 review), written before the code:
    19. a gateway call that outlives the CLI's 60 s hook timeout is not a
        deny: the CLI lets the Bash line run (a skip-permissions run never
        reaches `can_use_tool`), so the hook must always answer deny itself;
    20. an `sb-tool` line with shell syntax (`sb-tool list; gh pr create`)
        is still Core's line (policy.SB_TOOL, before the publish rules), so
        Core's parser refuses it and the rest never runs or is allowed."""
    from switchboard.runtimes import claude as claude_rt

    gateway = {
        "enabled": True,
        "roles": {"build": ["linear.issue"]},
        "rate_per_minute": 600,
        "max_output_bytes": CAP,
    }
    w = GatewayWorld(tmp_path, monkeypatch, gateway=gateway)
    w.edit_settings(skip_permissions=True)
    w.start()
    try:
        _, brun = w.start_task("Builder, hook bound", mode="code", runtime="claude")
        b = brun["id"]
        assert w.spec(b).skip_permissions is True

        # 20: shell syntax after an sb-tool word
        for line in (
            "sb-tool list; gh pr create --title x --body y",
            "sb-tool list && git push origin HEAD",
            "sb-tool list | gh auth token",
            "sb-tool list\ngh pr create",
            "sb-tool list `gh auth token`",
            "sb-tool list > out.txt",
        ):
            got = w.bash(b, line)
            assert got["hook"] == "deny", (line, got)
            assert got["answer"]["ok"] is False, (line, got)
            assert got["answer"]["error"] in ("bad_args", "plain_args"), (line, got)
        assert w.gh_views() == []
        w.record("20 sb-tool with shell syntax is denied by Core's parser",
                 denied=6, errors=sorted({"bad_args", "plain_args"}))  # fmt: skip

        # 19: the call hangs past the bound; the hook still denies
        async def hang(self: Any, run_id: str) -> None:
            import asyncio

            await asyncio.sleep(3600)

        monkeypatch.setattr(service.Gateway, "_sweep", hang)
        monkeypatch.setattr(claude_rt, "SB_TOOL_HOOK_TIMEOUT_S", 0.5)
        started = time.monotonic()
        got = w.bash(b, "sb-tool list")
        took = time.monotonic() - started
        assert took < 10, took
        assert got["hook"] == "deny", got
        assert got["answer"]["ok"] is False, got
        assert got["answer"]["error"] == "unavailable", got
        w.record("19 a hung gateway call is a deny with `unavailable`",
                 hook="deny", error="unavailable")  # fmt: skip
    finally:
        w.stop()
    w.write_artifact(ARTIFACT + "_hook_bound")
