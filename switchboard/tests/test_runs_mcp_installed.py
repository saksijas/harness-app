"""049 Task 9: runs load their scope's installs (jam, builders).

Failure modes, written before the code:
1. a jam or builder run misses its scope's installs, or gets another scope's;
2. a reviewer (or any read-only run) gets builder installs;
3. a Codex run silently lacks them (no note);
4. a tampered install loads, or fails the whole run instead of that server
   (Review Focus 5);
5. an installed read-only tool asks, or a write tool runs unasked;
6. the Rule of Two counts an installed server as unpinned (C).
"""

import asyncio
from pathlib import Path

import pytest

from switchboard.config import AccountConfig
from switchboard.core import capacity, mcp_pins
from switchboard.core import mcp_installs as mi
from switchboard.core.mcp_install_draft import Draft
from switchboard.core.mcp_pins import ServerDef
from switchboard.core.runs import CODEX_INSTALLED_NOTE, RunManager
from switchboard.runtimes import policy
from switchboard.runtimes.claude import ClaudeRuntime, _installed_read
from switchboard.runtimes.fake import FakeRuntime
from switchboard.security.probe import _pinned
from tests.test_worktrees import make_repo

TOOLS = [{"name": "search", "read_only": True}, {"name": "write", "read_only": False}]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def world(config, core, tmp_path):
    make_repo(config.repos[0].path)
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "x")
    )
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(
        core, config, {"claude": FakeRuntime(), "codex": FakeRuntime()}
    )

    async def prober(d):
        return list(TOOLS)

    installer = mi.McpInstaller(
        core, config, prober=prober, roots=(tmp_path / "worktrees",)
    )
    binary = tmp_path / "opt" / "srv"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    return manager, installer, binary


def activate(installer, binary, scope, name="sentry", value="v1"):
    d = ServerDef(name, "stdio", str(binary), (), None, {"TOKEN": ""}, None)
    row = installer.start(Draft(name, scope, mcp_pins.canonical(d), None, False), "m1")
    installer.save_secrets(row.id, {"TOKEN": value})
    row = run(installer.advance(row.id))
    return installer.approve(row.id, "me")


def jam_task(core):
    task = core.create_task("Idea", "app")
    with core.tx():
        core.conn.execute(
            "INSERT INTO jams (jam_id, task_id, repo, title, base_sha, created_at,"
            " last_active_at) VALUES ('j1', ?, 'app', 'Idea', ?, 'n', 'n')",
            (task.id, "a" * 40),
        )
    return task


def names(spec):
    return [x.server.name for x in spec.installed_mcp]


def test_jam_run_gets_jam_scope(world):
    manager, installer, binary = world
    core = manager.core
    activate(installer, binary, "@jam:app", "jamsrv")
    activate(installer, binary, "@builders:app", "buildsrv")
    task = jam_task(core)
    r = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    spec = manager._spec(r)
    assert names(spec) == ["jamsrv"] and spec.helper is True
    assert spec.installed_mcp[0].server.env == {"TOKEN": "v1"}
    assert spec.installed_pins.repo == "@jam:app"


def test_builder_gets_builders_scope(world):
    manager, installer, binary = world
    core = manager.core
    activate(installer, binary, "@builders:app", "buildsrv")
    activate(installer, binary, "@orchestrator", "orchsrv")
    task = core.create_task("t", "app")
    r = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    spec = manager._spec(r)
    assert spec.capability == "build" and names(spec) == ["buildsrv"]
    assert _installed_read(spec) == frozenset({"mcp__buildsrv__search"})


def test_reviewer_gets_none(world):
    manager, installer, binary = world
    core = manager.core
    activate(installer, binary, "@builders:app", "buildsrv")
    task = core.create_task("t", "app", mode="review")
    r = core.create_run(task.id, "claude", "review", "claude-a", "/w", "b")
    spec = manager._spec(r)
    assert spec.capability != "build" and spec.installed_mcp == ()


def test_codex_gets_note(world):
    manager, installer, binary = world
    core = manager.core
    activate(installer, binary, "@builders:app", "buildsrv")
    task = core.create_task("t", "app", runtime="codex")
    r = core.create_run(task.id, "codex", "build", "codex-a", "/w", "b")
    spec = manager._open_spec(r)
    assert spec.installed_mcp == ()
    texts = [
        e["text"] for e in core.events_for("run", r.id) if e["kind"] == "run.message"
    ]
    assert CODEX_INSTALLED_NOTE in texts


class Callbacks:
    def __init__(self):
        self.events = []

    async def record_runtime_event(self, run_id, kind, data):
        self.events.append((kind, data))


def test_tampered_secret_refuses_one(world, tmp_path):
    manager, installer, binary = world
    core = manager.core
    activate(installer, binary, "@builders:app", "good")
    bad = activate(installer, binary, "@builders:app", "bad")
    mi.write_secrets(installer.config, bad.id, {"TOKEN": "tampered"})
    task = core.create_task("t", "app")
    r = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    spec = manager._spec(r)
    rt = ClaudeRuntime.__new__(ClaudeRuntime)
    rt.callbacks = Callbacks()
    servers = run(rt._installed_servers(spec))
    assert list(servers) == ["good"]
    assert servers["good"]["args"][-1] == str(binary)
    ((kind, data),) = rt.callbacks.events
    assert kind == "run.runtime.mcp_install_refused" and data["name"] == "bad"
    assert "env differs" in data["reason"] and "tampered" not in repr(data)


def test_policy_read_only_allowed_write_asked():
    read = frozenset({"mcp__srv__search"})
    cwd = Path("/w")
    d = policy.decide("mcp__srv__search", {}, cwd, (), "build", installed_read=read)
    assert d.kind == "allow"
    assert (
        policy.decide("mcp__srv__write", {}, cwd, (), "build", installed_read=read).kind
        == "ask"
    )
    # a helper (a jam) never runs an installed write; a read still runs
    assert (
        policy.decide(
            "mcp__srv__write",
            {},
            cwd,
            (),
            "read_only",
            helper=True,
            installed_read=read,
        ).kind
        == "deny"
    )
    assert (
        policy.decide(
            "mcp__srv__search",
            {},
            cwd,
            (),
            "read_only",
            helper=True,
            installed_read=read,
        ).kind
        == "allow"
    )


def test_rule_of_two_builder_installed_not_c(world):
    manager, installer, binary = world
    core = manager.core
    activate(installer, binary, "@builders:app", "buildsrv")
    task = core.create_task("t", "app")
    r = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    spec = manager._spec(r)
    assert "buildsrv" in _pinned(spec)


def test_probe_report_shows_no_values():
    from switchboard.security.probe import _mcp_view

    view = _mcp_view(
        {"s": {"type": "stdio", "command": "/bin/x", "env": {"TOKEN": "sk-1"}}}
    )
    assert view == {
        "s": {"type": "stdio", "command": "/bin/x", "env": {"TOKEN": "<set>"}}
    }
