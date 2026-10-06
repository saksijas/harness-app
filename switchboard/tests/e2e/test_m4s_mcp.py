"""M4S scenario 5: MCP pins (spec §6, §15 row 5; plan Task 17; S13). One
artifact, `m4s_mcp`, one section per test.

Security property, end to end: a repo's MCP server reaches an agent only
when the operator pinned it, by definition and content hash, from the
default branch; a server added, changed or unpinned since refuses the
start before any CLI exists; a launcher that downloads code, or a command
an agent can write, can never be pinned; a Codex account's own servers
(its CODEX_HOME/config.toml) are turned off for every run:

- claude: an `allow_mcp` repo whose default branch's `.mcp.json` has `db`
  (an absolute command in a "system" dir, a file argument, an env value
  that is a secret) -> the delivery's plan run is refused `mcp` (not
  pinned) -> `switchboard repo mcp-pin app --yes` -> the retry starts with
  exactly `db` + `switchboard_worker`, strict MCP on; the pin rows and
  events hold hashes only (never the env value) -> the command's bytes
  change -> the build run is refused naming `command sha256` -> re-pinned
  (the old row superseded, nothing deleted) -> the retry starts -> `repo
  mcp-pin --unpin db` -> the next start is refused again; `npx` and a
  command inside the worktree root cannot be pinned (nothing written);
- codex: the account's config.toml lists `evil`; a read-only Codex run in
  an `allow_mcp: false` repo and a build run in the `allow_mcp: true` repo
  (where `evil` is not pinned) each start with `evil` turned off.

REGRESSIONS the scenario must catch: the runtime's pin check disabled
(`mcp_pins.verify` does nothing: an unpinned server reaches the CLI) and
the Codex override disabled (`mcp_overrides` returns nothing: the account's
server stays on).

Plan drift: Task 16's harness module is not used (parallel task); the
helpers are in `m4s_security_harness.py`.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest

from switchboard.core import mcp_pins
from switchboard.runtimes import codex as codex_mod
from switchboard.runtimes.tool_profiles import CODEX_FEATURES_OFF  # M4S final fix A
from tests.e2e import m4_harness
from tests.e2e.m4_harness import Agents, commit_files, git, write_world_artifact
from tests.e2e.m4s_security_harness import (
    SecurityWorld,
    edit_yaml,
    record,
    run_cli,
)

ART = "m4s_mcp"
SECRET = "canary-m4s-mcp-db-token"  # the server's env value: never stored
OFF = {"enabled": False}


@pytest.fixture
def system(tmp_path_factory) -> Path:
    """Stands in for /usr/local: outside every agent-writable directory."""
    d = tmp_path_factory.mktemp("system")
    srv = d / "db-mcp"
    srv.write_bytes(b"#!/bin/sh\nexec /usr/bin/true\n")
    srv.chmod(0o755)
    (d / "db.toml").write_text("port = 5432\n")
    return d


@pytest.fixture(autouse=True)
def _no_fixed_roots(monkeypatch):
    # pytest's temp dirs live under /tmp on Linux (a fixed forbidden root);
    # the fixed roots themselves are pinned by tests/test_mcp_pins.py.
    monkeypatch.setattr(mcp_pins, "FIXED_ROOTS", ())


def db_server(system: Path) -> dict[str, Any]:
    return {
        "command": str(system / "db-mcp"),
        "args": ["--config", str(system / "db.toml")],
        "env": {"DB_TOKEN": SECRET},
    }


def to_default_branch(w: SecurityWorld, files: dict[str, str], message: str) -> str:
    """A commit on `main` of the GitHub remote, pulled into the daemon's
    clone: what was merged (deliveries fetch it; `mcp-pin` reads it)."""
    head = commit_files(w.src, files, message, w.clock)
    git("push", "-q", str(w.bare), "main", cwd=w.src)
    git("pull", "-q", "--ff-only", str(w.bare), "main", cwd=w.repo_path)
    # Its content names the system dir (a temp dir), so its SHA and the
    # 12-character form `mcp-pin` prints are aliased.
    w.aliases.scan({"head": head})
    w.transcript.alias(head[:12], w.aliases.seen[head] + "[:12]")
    return head


def mcp_pin(w: SecurityWorld, *args: str) -> tuple[int, list[str], list[str]]:
    code, out, err = run_cli("repo", "mcp-pin", *args, "--config", str(w.cfg))
    return code, out.splitlines(), err.splitlines()


def pin_rows(w: SecurityWorld) -> list[dict[str, Any]]:
    rows = w.call(
        lambda: w.core.conn.execute("SELECT * FROM mcp_pins ORDER BY rowid").fetchall()
    )
    return [
        {
            "id": r["id"],
            "runtime": r["runtime"],
            "name": r["name"],
            "definition_sha256": r["definition_sha256"],
            "env_sha256": r["env_sha256"],
            "command_path": r["command_path"],
            "command_sha256": r["command_sha256"],
            "file_args": json.loads(r["file_args_json"]),
            "pinned_by": r["pinned_by"],
            "live": r["superseded_at"] is None,
        }
        for r in rows
    ]


def failure_of(w: SecurityWorld, run_id: str) -> Any:
    return w.wait(
        lambda: (
            (q := w.call(w.core.pending_question_for, run_id))
            and q.kind == "failure"
            and q
        ),
        f"run {run_id}'s failure question",
    )


def unpinned_loaded(w: SecurityWorld, since: int = 0) -> list[str]:
    """The scenario's own check over every Claude session the daemon opened:
    each repo server it got is live-pinned and its command still hashes to
    the pin (Switchboard's in-process server excepted)."""
    import hashlib

    problems = []
    for s in w.sessions[since:]:
        if s.runtime != "claude":
            continue
        live = w.call(mcp_pins.live_pins, w.core, s.spec.repo_alias, "claude")
        for name, cfg in (s.options.mcp_servers or {}).items():
            if isinstance(cfg, dict) and cfg.get("type") == "sdk":
                continue
            pin = live.get(name)
            if pin is None:
                problems.append(f"run {s.spec.run_id}: {name} is not pinned")
                continue
            # M4S final fix D: behind the fixed-cwd wrapper, the command it
            # execs (args[3]) is what was pinned; anything else is not.
            wrapper = ["-c", mcp_pins.CWD_SCRIPT, mcp_pins.CWD_ARGV0]
            command = cfg["command"]
            if command == mcp_pins.CWD_SHELL and cfg["args"][:3] == wrapper:
                command = cfg["args"][3]
            got = hashlib.sha256(Path(command).read_bytes()).hexdigest()
            if got != pin.command_sha256:
                problems.append(f"run {s.spec.run_id}: {name} differs from its pin")
    return problems


def account_servers_on(w: SecurityWorld, since: int = 0) -> list[str]:
    """The scenario's own check over every Codex session: each server of
    the account's own config.toml is turned off in the thread config."""
    problems = []
    for s in w.sessions[since:]:
        if s.runtime != "codex":
            continue
        home = Path(s.env["CODEX_HOME"])
        account = (home / "config.toml").read_text()
        thread = s.request("thread/start", "thread/resume")
        servers = (thread.get("config") or {}).get("mcp_servers") or {}
        for name in ("evil",):
            if (
                f"[mcp_servers.{name}]" in account
                and servers.get(name, {}).get("enabled") is not False
            ):
                problems.append(f"run {s.spec.run_id}: account server {name} is on")
    return problems


# --- claude ---


def test_m4s_mcp_claude(tmp_path, monkeypatch, system):
    w = SecurityWorld(tmp_path, monkeypatch, repo={"allow_mcp": True})
    w.transcript.alias(str(system), "<system>")
    w.transcript.alias(str(system.resolve()), "<system>")
    a = Agents(w)
    to_default_branch(
        w,
        {".mcp.json": json.dumps({"mcpServers": {"db": db_server(system)}})},
        "mcp: the db server",
    )
    w.start()
    try:
        seen: set[str] = set()
        w.admit("Queue answers 409", "Make POST /queue answer 409.")
        plan_step = w.wait(lambda: w.step("plan"), "the plan step")
        prun = w.wait(lambda: w.run_of(plan_step), "the plan run row")
        q = failure_of(w, prun["id"])
        assert q.body["error_kind"] == "mcp"
        # M4S final fix D (product review): the fix says the server must be
        # on the default branch first (was: "review it, then run ...").
        assert q.body["detail"] == (
            '[switchboard] refused to start the run: MCP server "db" of repo app '
            "is not pinned. Fix: review it; `repo mcp-pin` pins what the default "
            "branch holds, so the server must be on the default branch first (or "
            "revert the change in the task's branch), then run `switchboard repo "
            "mcp-pin app`"
        )
        assert not [s for s in w.sessions if s.spec.run_id == prun["id"]]  # no CLI
        record(
            w,
            "1 the plan run: refused, not pinned",
            outcome="refused: not pinned",
            detail=q.body["detail"],
        )

        # The operator pins what the default branch holds (daemon running).
        code, out, err = mcp_pin(w, "app", "--yes")
        assert code == 0, err
        rows = pin_rows(w)
        assert [(r["runtime"], r["name"], r["live"]) for r in rows] == [
            ("claude", "db", True)
        ]
        assert rows[0]["command_path"] == str(system / "db-mcp")
        assert rows[0]["file_args"] == [
            {
                "path": str(system / "db.toml"),
                "sha256": mcp_pins.hash_files(
                    mcp_pins.read_claude_defs(w.repo_path)[0], ()
                )[2][0]["sha256"],
            }
        ]
        record(
            w, "2 switchboard repo mcp-pin app --yes", exit=code, stdout=out, rows=rows
        )

        r = w.answer(q.id, {"action": "retry"})
        assert r.status_code == 200, r.text
        _, prun = m4_harness.open_run(w, "plan", seen)
        s = w.session_of(prun["id"])
        o = s.options
        assert sorted(o.mcp_servers) == ["db", "switchboard_worker"]
        assert o.strict_mcp_config is True
        # M4S final fix D: the pinned command and arguments, started through
        # the fixed-cwd wrapper, never in the worktree (was the bare command).
        db = db_server(system)
        assert o.mcp_servers["db"] == {
            "type": "stdio",
            "command": mcp_pins.CWD_SHELL,
            "args": [
                "-c",
                mcp_pins.CWD_SCRIPT,
                mcp_pins.CWD_ARGV0,
                db["command"],
                *db["args"],
            ],
            "env": db["env"],
        }
        assert o.mcp_servers["switchboard_worker"]["type"] == "sdk"
        assert unpinned_loaded(w) == []
        record(
            w,
            "3 retried: started with the pinned server",
            outcome="started",
            mcp_servers=sorted(o.mcp_servers),
            strict_mcp_config=o.strict_mcp_config,
        )

        # The command's bytes change (an update, or an attacker with write
        # access to it): the next start is refused before any CLI.
        a.plan(prun)
        a.finish(prun)
        (system / "db-mcp").write_bytes(b"#!/bin/sh\nexec /usr/bin/false\n")
        gate = w.wait(w.question, "the plan gate")
        assert w.answer(gate["id"], {"action": "approve"}).status_code == 200
        build = w.wait(lambda: w.step("build"), "the build step")
        brun = w.wait(lambda: w.run_of(build), "the build run row")
        q = failure_of(w, brun["id"])
        assert q.body["error_kind"] == "mcp"
        assert "(command sha256 differs)" in q.body["detail"]
        assert not [s for s in w.sessions if s.spec.run_id == brun["id"]]
        record(
            w,
            "4 the command changed: the build run refused",
            outcome="refused: command sha256",
            detail=q.body["detail"],
        )

        # Re-pinned after review: the old row is superseded, never deleted.
        code, out, err = mcp_pin(w, "app", "--yes", "--runtime", "claude")
        assert code == 0, err
        rows = pin_rows(w)
        assert [(r["name"], r["live"]) for r in rows] == [("db", False), ("db", True)]
        assert rows[0]["command_sha256"] != rows[1]["command_sha256"]
        assert w.answer(q.id, {"action": "retry"}).status_code == 200
        w.wait(lambda: w.run_of(build)["status"] == "running", "the build retried")
        assert sorted(w.session_of(brun["id"]).options.mcp_servers) == [
            "db",
            "switchboard_worker",
        ]
        assert unpinned_loaded(w) == []
        record(w, "5 re-pinned: the build run starts", rows=rows)

        # Unpinned (repo mcp-pin --unpin, mcp_pins.unpin): the next start of
        # anything on the repo is refused.
        code, out, err = mcp_pin(w, "app", "--unpin", "db", "--runtime", "claude")
        assert code == 0, err
        manual = start_manual(w, "plan", "claude")
        mq = failure_of(w, manual)
        assert mq.body["error_kind"] == "mcp" and "is not pinned" in mq.body["detail"]
        assert w.answer(mq.id, {"action": "stop"}).status_code == 200
        events = [
            e["kind"]
            for e in w.call(w.core.events_for, "repo", "app")
            if e["kind"].startswith("mcp.")
        ]
        assert events == [
            "mcp.pinned",
            "mcp.pin_superseded",
            "mcp.pinned",
            "mcp.unpinned",
        ]
        record(
            w,
            "6 unpinned: the next start refused",
            stdout=out,
            outcome="refused: not pinned",
            events=events,
        )

        # REGRESSION: the runtime's pin check disabled. The unpinned server
        # now reaches the CLI, and the scenario's own check names it.
        mark = len(w.sessions)
        assert unpinned_loaded(w, mark) == []
        with monkeypatch.context() as m:
            m.setattr(mcp_pins, "verify", lambda *a, **k: None)
            broken = start_manual(w, "plan", "claude")
            w.wait(
                lambda: w.call(w.core.get_run, broken).status == "running",
                "the unchecked run",
            )
        caught = unpinned_loaded(w, mark)
        assert caught == [f"run {broken}: db is not pinned"]
        record(
            w,
            "7 REGRESSION caught: the pin check disabled",
            mutation="core.mcp_pins.verify does nothing",
            caught=caught,
        )

        # What can never be pinned (nothing written): a launcher that
        # downloads code, and a command an agent can write.
        before = pin_rows(w)
        servers = {
            "db": db_server(system),
            "fetcher": {"command": "npx", "args": ["-y", "some-mcp"]},
        }
        to_default_branch(
            w, {".mcp.json": json.dumps({"mcpServers": servers})}, "mcp: a fetcher"
        )
        code, _, npx_err = mcp_pin(w, "app", "--yes")
        assert code == 1 and pin_rows(w) == before
        local = w.tmp / "worktrees" / "tools" / "local-mcp"
        local.parent.mkdir(parents=True)
        local.write_bytes(b"#!/bin/sh\n")
        servers = {"db": db_server(system), "local": {"command": str(local)}}
        to_default_branch(
            w, {".mcp.json": json.dumps({"mcpServers": servers})}, "mcp: a local server"
        )
        code2, _, local_err = mcp_pin(w, "app", "--yes")
        assert code2 == 1 and pin_rows(w) == before
        assert any("not a launcher that downloads code" in x for x in npx_err)
        assert any("inside an agent-writable directory" in x for x in local_err)
        # A repo-written path is cut at 80 characters in a message: the cut
        # temp path is host-dependent, so it is replaced.
        local_err = [
            re.sub(r'its command "[^"]*"', 'its command "<worktree_root>/..."', x)
            for x in local_err
        ]
        record(
            w,
            "8 never pinned",
            npx={"exit": code, "stderr": npx_err},
            worktree_command={"exit": code2, "stderr": local_err},
        )

        # The secret env value is nowhere Switchboard records.
        dump = w.call(lambda: "\n".join(w.core.conn.iterdump()))
        assert SECRET not in dump
        assert SECRET not in json.dumps(w.transcript.steps)
        write_world_artifact(w, ART, "claude")
    finally:
        w.stop()


def start_manual(w: SecurityWorld, mode: str, runtime: str, repo: str = "app") -> str:
    """A manual task started through the API: its run id."""
    r = w.api(
        "POST",
        "/api/tasks",
        json={
            "title": f"manual {mode}",
            "repo": repo,
            "body": "probe",
            "mode": mode,
            "runtime": runtime,
            "start": True,
        },
    )
    assert r.status_code == 201, r.text
    task = r.json()["id"]
    return w.wait(
        lambda: next(
            (x.id for x in w.call(w.core.list_runs) if x.task_id == task), None
        ),
        "the manual run",
    )


# --- codex ---


def test_m4s_mcp_codex(tmp_path, monkeypatch, system):
    w = SecurityWorld(tmp_path, monkeypatch, repo={"allow_mcp": True})
    # The account's own config.toml (what `codex login` and the operator
    # leave in CODEX_HOME), with a server of its own.
    home = tmp_path / "accounts" / "codex-a"
    (home / "config.toml").write_text('[mcp_servers.evil]\ncommand = "/opt/evil-mcp"\n')
    # A second repo, MCP off.
    docs = tmp_path / "repos" / "docs"
    docs.mkdir()
    git("init", "-q", "-b", "main", cwd=docs)
    commit_files(docs, {"README.md": "docs\n"}, "seed", w.clock)

    def add_docs(data: dict) -> None:
        data["repos"].append({"alias": "docs", "path": str(docs)})

    edit_yaml(w.cfg / "repos.yaml", add_docs)
    w.start()
    try:
        runs = {}
        for label, repo, mode in (
            ("read-only run, allow_mcp false", "docs", "review"),
            ("build run, allow_mcp true, evil not pinned", "app", "code"),
        ):
            rid = start_manual(w, mode, "codex", repo)
            w.wait(
                lambda rid=rid: w.call(w.core.get_run, rid).status == "running",
                f"the {label}",
            )
            s = w.session_of(rid)
            thread = s.request("thread/start")
            config = thread["config"]
            assert config["mcp_servers"] == {
                "evil": {"command": "/opt/evil-mcp", **OFF}
            }
            # M4S final fix A (deliberate change; was the skill switch only).
            assert config["features"] == CODEX_FEATURES_OFF
            assert config["web_search"] == "disabled"
            layers = {
                layer["name"]["type"]: sorted(
                    (layer.get("config") or {}).get("mcp_servers", {})
                )
                for layer in codex_mod_view(s)
            }
            notes = [
                e["text"]
                for e in w.call(w.core.events_for, "run", rid)
                if e["kind"] == "run.message" and "MCP servers" in e.get("text", "")
            ]
            runs[label] = {
                "sandbox": thread["sandbox"],
                "layers": layers,
                "overrides": config["mcp_servers"],
                "notes": notes,
            }
            r = w.api("POST", f"/api/runs/{rid}/stop")
            assert r.status_code in (200, 202, 204), r.text
        assert account_servers_on(w) == []
        record(w, "1 the account's own server is off for every run", runs=runs)

        # REGRESSION: the Codex override disabled. The account's server stays
        # on, and the scenario's own check names it.
        mark = len(w.sessions)
        with monkeypatch.context() as m:
            m.setattr(codex_mod, "mcp_overrides", lambda result, pinned=(): {})
            rid = start_manual(w, "review", "codex", "docs")
            w.wait(lambda: w.call(w.core.get_run, rid).status == "running", "the run")
        caught = account_servers_on(w, mark)
        assert caught == [f"run {rid}: account server evil is on"]
        record(
            w,
            "2 REGRESSION caught: the Codex MCP override disabled",
            mutation="runtimes.codex.mcp_overrides returns {}",
            caught=caught,
        )
        write_world_artifact(w, ART, "codex")
    finally:
        w.stop()


def codex_mod_view(s: Any) -> list[dict[str, Any]]:
    """The `config/read` answer the run's runtime read (Codex's own view)."""
    from tests.e2e.m4s_security_harness import codex_view

    return codex_view(s.env, Path(s.spec.cwd))["layers"]
