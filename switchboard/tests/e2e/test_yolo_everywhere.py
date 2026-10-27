"""Pair Task 20: YOLO everywhere (operator-approved 2026-10-19).

`yolo: true` is the default in code (switchboard.yaml `yolo`, inherited by
every repo whose repos.yaml entry does not say `yolo: false`). A yolo run is
never asked: what a grant covers runs unasked, everything else is denied
with a reason to the agent. Codex workers run with approvals off
(`approvalPolicy: "never"`) inside their sandbox. The sandbox, Pair's push
and gh guards, the plan gate, the PR and the orchestrator's closed tool list
are unchanged; Pair runs ignore yolo.

One laptop capture world (PairGuardWorld: the real ClaudeRuntime with its
real `can_use_tool`, the real CodexRuntime against the scripted app-server,
the real RunManager). Repos: `app` (no `yolo` key: inherits the default)
and `lib` (`yolo: false`, the positive control).

Failure modes written down before the code:
1. a repo does not inherit the default, or one cannot opt out (`yolo:
   false` on the repo, or on switchboard.yaml with one repo back on);
2. a remaining ask (an edit outside the worktree, an excluded command, an
   escape flag, a changed skill) still raises an operator question;
3. the deny carries no reason, or the wrong one, for the agent;
4. in-worktree work is asked again, or runs unaudited;
5. Codex still asks (`on-request` on a yolo repo) or leaves its sandbox
   (another sandbox policy, network on); or a repo with `yolo: false` lost
   its approvals;
6. yolo loosens what it must not: the Bash sandbox, Pair's push guard, a
   Pair run (it must ignore yolo), the orchestrator's closed tool list;
7. AskUserQuestion (a decision, not a permission ask) stops reaching the
   operator;
8. doctor is silent about an inherited yolo (tests/test_doctor_yolo.py).
"""

import asyncio
import inspect
from pathlib import Path

import yaml
from claude_agent_sdk import PermissionResultAllow, ToolPermissionContext

from switchboard.config import load_config, repo_yolo
from switchboard.core import grants
from switchboard.orchestrator import policy as orchestrator_policy
from switchboard.orchestrator.policy import (
    TASK_WAKE_TOOLS,  # 031 Task 2
    TOOL_NAMES,
    UNGATED_TOOLS,
    USER_WAKE_TOOLS,
    orchestrator_allows,
)
from switchboard.runtimes.policy import (
    DENY_YOLO_OUTSIDE,
    DENY_YOLO_UNSANDBOXED,
)
from tests.e2e.m4_harness import (
    codex_received,
    codex_script,
    git,
)
from tests.e2e.pair_harness import PairGuardWorld

ARTIFACT = "yolo_everywhere"
ACCOUNTS = ("claude-a", "claude-b", "claude-c", "codex-a")
CHAIN = "uv run pytest -q && ruff check . | tee lint.txt"
SKILL_FILE = ".claude/skills/deploy/SKILL.md"
CTX_ASK = ToolPermissionContext(tool_use_id="tu_yolo_ask")


# --- 1: the default and the opt-out (config only) ---------------------------


def write_config(tmp_path: Path, settings: dict, repos: list[dict]):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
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


def test_repos_inherit_the_global_default(tmp_path) -> None:
    repos = [{"alias": "app"}, {"alias": "lib", "yolo": False}]
    cfg = write_config(tmp_path, {}, repos)
    assert cfg.settings.yolo is True
    assert repo_yolo(cfg, "app") is True and repo_yolo(cfg, "lib") is False
    [g] = grants.config_grants(cfg)
    assert g.id == "yolo:app" and "inherited" in g.reason


def test_global_off_and_one_repo_on(tmp_path) -> None:
    cfg = write_config(
        tmp_path, {"yolo": False}, [{"alias": "app", "yolo": True}, {"alias": "lib"}]
    )
    assert [g.id for g in grants.config_grants(cfg)] == ["yolo:app"]
    assert grants.config_grants(cfg)[0].reason == "repos.yaml yolo: true"


# --- 2-7: the world -------------------------------------------------------------


def make_world(tmp_path, monkeypatch) -> tuple[PairGuardWorld, Path]:
    w = PairGuardWorld(
        tmp_path, monkeypatch, codex_runtime="app_server", accounts=ACCOUNTS
    )
    w.edit_settings(max_concurrent_runs=8, sandbox={"excluded_commands": ["docker"]})
    # the default in code: no `yolo` key in switchboard.yaml at all
    path = w.cfg / "switchboard.yaml"
    data = yaml.safe_load(path.read_text())
    data.pop("yolo", None)
    path.write_text(yaml.safe_dump(data))
    # `app` inherits; `lib` (a second clone of the remote) says no
    lib = tmp_path / "repos" / "lib"
    git("clone", "-q", str(w.bare), str(lib), cwd=tmp_path)
    path = w.cfg / "repos.yaml"
    data = yaml.safe_load(path.read_text())
    data["repos"][0].pop("yolo", None)
    data["repos"].append({"alias": "lib", "path": str(lib), "yolo": False})
    path.write_text(yaml.safe_dump(data))
    log = codex_script(w, {"turns": []})
    return w, log


def start(w: PairGuardWorld, title: str, repo: str, runtime: str = "claude") -> dict:
    r = w.api(
        "POST",
        "/api/tasks",
        json={"title": title, "repo": repo, "start": True, "mode": "code",
              "runtime": runtime},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    runs = w.wait(lambda: w.api("GET", f"/api/tasks/{tid}").json()["runs"], title)
    return runs[0]


def questions(w: PairGuardWorld, run_id: str) -> list[list]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT kind, status FROM questions WHERE run_id = ? ORDER BY rowid",
            (run_id,),
        ).fetchall()
    )
    return [[r["kind"], r["status"]] for r in rows]


def audits(w: PairGuardWorld, run_id: str) -> list[dict]:
    return [
        {k: e[k] for k in ("grant_id", "tool", "summary")}
        for e in w.call(w.core.events_for, "run", run_id)
        if e["kind"] == "permission.auto_allowed"
    ]


def run_spec(w: PairGuardWorld, run_id: str):
    return w.manager._spec(w.run_row(run_id))


def outcome(got) -> list:
    return [got.behavior, getattr(got, "message", "")]


def test_yolo_everywhere(tmp_path, monkeypatch) -> None:
    w, log = make_world(tmp_path, monkeypatch)
    w.start()
    try:
        assert w.config.settings.yolo is True
        assert [repo_yolo(w.config, a) for a in ("app", "lib")] == [True, False]

        # 2-3. app's Builder (its worktree's skills checked against its
        # base; 031 Task 14: its manual run, a delivery's build before):
        # every remaining ask is a deny with a reason
        _, b = w.start_task("Queue 409 (yolo everywhere)", mode="code")
        wt = Path(w.run_row(b["id"]).worktree)
        (wt / SKILL_FILE).parent.mkdir(parents=True)
        (wt / SKILL_FILE).write_text("---\nname: deploy\n---\nchanged\n")
        rows = [
            ("Write", {"file_path": "/etc/x"}, DENY_YOLO_OUTSIDE),
            ("Bash", {"command": "docker ps"}, DENY_YOLO_UNSANDBOXED),
            ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True},
             DENY_YOLO_UNSANDBOXED),
            # (031 Task 14: the changed-skill deny needs the hook guard's base
            # of a build worktree, which only Deliver's build read: gap G2)
        ]  # fmt: skip
        denied = []
        for tool, inp, reason in rows:
            got = w.can_use_tool(b["id"], tool, inp)
            assert outcome(got) == ["deny", reason], (tool, inp, outcome(got))
            denied.append([tool, inp, got.message])
        assert questions(w, b["id"]) == []
        # 4. in-worktree work runs unasked, audited under yolo:app
        ok = w.can_use_tool(b["id"], "Bash", {"command": CHAIN})
        assert ok.behavior == "allow"
        assert audits(w, b["id"])[-1]["grant_id"] == "yolo:app"
        assert run_spec(w, b["id"]).yolo is True
        w.record(
            "1 app (inherits yolo): remaining asks denied with a reason, none asked;"
            " in-worktree work runs unasked and is audited",
            denied=denied,
            chained=ok.behavior,
            audit=audits(w, b["id"]),
            questions=questions(w, b["id"]),
        )

        # 7. AskUserQuestion still reaches the operator (a decision)
        q = {"question": "Which queue?", "options": [{"label": "a"}]}
        options = w.claude_client(b["id"]).options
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
        w.record("2 AskUserQuestion still asks the operator (a decision)",
                 questions=questions(w, b["id"]))  # fmt: skip

        # 1/5. lib (yolo: false): the same call still asks (positive control)
        lb = start(w, "Builder on lib", "lib")
        got = w.can_use_tool(lb["id"], "Write", {"file_path": "/etc/x"})
        assert got.behavior == "ask"
        assert run_spec(w, lb["id"]).yolo is False
        w.record("3 lib (yolo: false): an edit outside the worktree still asks",
                 outside=got.behavior, questions=questions(w, lb["id"]))  # fmt: skip

        # 5. Codex: approvals off on app, inside its sandbox; on-request on lib
        cx = start(w, "Codex builder on app", "app", runtime="codex")
        w.wait(lambda: codex_received(log, "turn/start"), "app's Codex turn")
        [thread] = codex_received(log, "thread/start")
        [turn] = codex_received(log, "turn/start")
        assert thread["approvalPolicy"] == "never" and turn["approvalPolicy"] == "never"
        policy = turn["sandboxPolicy"]
        assert policy["type"] == "workspaceWrite" and policy["networkAccess"] is False
        assert thread["sandbox"] == "workspace-write"
        cl = start(w, "Codex builder on lib", "lib", runtime="codex")
        w.wait(lambda: len(codex_received(log, "turn/start")) == 2, "lib's turn")
        lib_turn = codex_received(log, "turn/start")[-1]
        assert lib_turn["approvalPolicy"] == "on-request"
        assert codex_received(log, "thread/start")[-1]["approvalPolicy"] == "on-request"
        w.record(
            "4 Codex: approvals off on app inside workspaceWrite (no network);"
            " on-request on lib",
            app=[thread["approvalPolicy"], turn["approvalPolicy"], policy["type"],
                 policy["networkAccess"]],
            lib=[lib_turn["approvalPolicy"], lib_turn["sandboxPolicy"]["type"]],
            runs=[w.run_row(cx["id"]).runtime, w.run_row(cl["id"]).runtime],
        )  # fmt: skip

        # 6. what yolo never changes
        sandbox = w.claude_client(b["id"]).options.sandbox
        assert sandbox["enabled"] is True
        author = w.start_pair_author("Pair author on app")
        push = w.can_use_tool(author["id"], "Bash", {"command": "git push origin main"})
        assert push.behavior == "deny"
        assert run_spec(w, author["id"]).yolo is False  # Pair runs ignore yolo
        # 031 Task 2, a deliberate change: design B's third class too.
        assert set(TOOL_NAMES) == (
            USER_WAKE_TOOLS | TASK_WAKE_TOOLS | set(UNGATED_TOOLS)
        )
        # end 031 Task 2
        assert not orchestrator_allows("Bash", {"command": "ls"}, [wt])
        assert "repo_yolo" not in inspect.getsource(orchestrator_policy)
        w.record(
            "5 unchanged: the Bash sandbox, the Pair push guard, Pair runs not"
            " yolo, the orchestrator's closed tool list",
            sandbox_enabled=sandbox["enabled"],
            pair_push=push.behavior,
            pair_spec_yolo=False,
            orchestrator_bash=False,
        )
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)
