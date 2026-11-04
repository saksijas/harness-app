"""042 Task 2: which runs get the code graph, the refresh, the measure.

Failure modes, written before the code:
1. a reviewer, helper, Codex run or a repo that is off gets the server;
2. the server comes from a second loader (it must be one more `Loaded`
   entry, verified with 049's installs, their pins kept);
3. Spend cannot tell a run with the graph from one without (runs.code_graph);
4. two refreshes of one worktree start two builds.
"""

import asyncio
import sqlite3

import pytest

from switchboard.config import AccountConfig
from switchboard.core import capacity, code_graph, migrations
from switchboard.core import mcp_installs as mi
from switchboard.core.mcp_install_draft import Draft
from switchboard.core.mcp_pins import ServerDef, canonical
from switchboard.core.runs import RunManager
from switchboard.core.store import SCHEMA
from switchboard.runtimes.claude import _installed_read
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo


@pytest.fixture
def world(config, core, tmp_path):
    make_repo(config.repos[0].path)
    config.accounts.append(
        AccountConfig(alias="codex-a", provider="codex", config_dir=tmp_path / "x")
    )
    capacity.sync_accounts(core, config.accounts)
    binary = tmp_path / "opt" / "graphify-mcp"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    config.settings.code_graph.server = binary
    config.repos[0].code_graph = True
    assert code_graph.pin_repos(core, config) == {"app": None}
    manager = RunManager(
        core, config, {"claude": FakeRuntime(), "codex": FakeRuntime()}
    )
    return manager, binary


def graph(spec):
    return [x for x in spec.installed_mcp if x.server.name == "code_graph"]


def build_run(core, mode=None, runtime="claude", account="claude-a", role="build"):
    kw = {"mode": mode} if mode else {}
    if runtime != "claude":
        kw["runtime"] = runtime
    task = core.create_task("t", "app", **kw)
    return core.create_run(task.id, runtime, role, account, "/w/app/t", "b")


def test_builder_gets_the_graph(world):
    manager, binary = world
    spec = manager._spec(build_run(manager.core))
    (x,) = graph(spec)
    assert x.server.command == str(binary) and x.server.args == ()
    assert x.server.env == {"GRAPHIFY_BACKEND": "none"}
    assert x.read_only == frozenset(code_graph.GRAPH_TOOLS)
    assert "code_graph" in spec.installed_pins.by_name()
    assert str(spec.code_graph) == "/w/app/t"
    assert "mcp__code_graph__query_graph" in _installed_read(spec)


def test_planner_gets_the_graph(world):
    manager, _ = world
    spec = manager._spec(build_run(manager.core, mode="plan", role="plan"))
    assert graph(spec) and spec.code_graph is not None


def test_reviewer_codex_and_off_repo_get_none(world, config):
    manager, _ = world
    core = manager.core
    review = manager._spec(build_run(core, mode="review", role="review"))
    assert graph(review) == [] and review.code_graph is None
    codex = manager._open_spec(build_run(core, runtime="codex", account="codex-a"))
    assert graph(codex) == [] and codex.code_graph is None
    config.repos[0].code_graph = False
    assert graph(manager._spec(build_run(core))) == []
    config.repos[0].code_graph = True
    config.settings.code_graph.enabled = False
    assert graph(manager._spec(build_run(core))) == []


def test_builders_installs_keep_their_pins(world, tmp_path):
    manager, binary = world
    core = manager.core

    async def prober(d):
        return [{"name": "search", "read_only": True}]

    inst = mi.McpInstaller(core, manager.config, prober=prober, roots=())
    d = ServerDef("sentry", "stdio", str(binary), (), None, {}, None)
    row = inst.start(Draft("sentry", "@builders:app", canonical(d), None, False), "m")
    row = asyncio.run(inst.advance(row.id))
    inst.approve(row.id, "me")
    spec = manager._spec(build_run(core))
    assert [x.server.name for x in spec.installed_mcp] == ["sentry", "code_graph"]
    assert set(spec.installed_pins.by_name()) == {"sentry", "code_graph"}


def test_code_graph_is_a_reserved_install_name():
    with pytest.raises(mi.InstallError):
        mi.check_name("code_graph")


def test_migration_41_and_the_measure(world):
    manager, _ = world
    core = manager.core
    assert migrations.LATEST_VERSION >= 41
    r1, r2, r3 = (build_run(core) for _ in range(3))
    asyncio.run(
        manager.record_runtime_event(r1.id, "run.runtime.code_graph_loaded", {})
    )
    asyncio.run(
        manager.record_runtime_event(
            r2.id, "run.runtime.code_graph_unavailable", {"reason": "x"}
        )
    )
    got = {
        r["id"]: r["code_graph"]
        for r in core.conn.execute("SELECT id, code_graph FROM runs")
    }
    assert (got[r1.id], got[r2.id], got[r3.id]) == (1, 0, None)


def test_migration_41_upgrade(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.db", isolation_level=None)
    conn.executescript(SCHEMA)
    migrations.migrate(conn, [m for m in migrations.MIGRATIONS if m[0] <= 40])
    migrations.migrate(conn)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(runs)")]
    assert "code_graph" in cols


def test_refresh_dedupes_per_worktree(world, monkeypatch, tmp_path):
    manager, _ = world
    core = manager.core
    wt = tmp_path / "wt"
    wt.mkdir()
    task = core.create_task("t", "app")
    r = core.create_run(task.id, "claude", "build", "claude-a", str(wt), "b")
    calls = []

    def fake_ensure(repo_path, worktree, settings, lock_dir, **kw):
        calls.append((worktree, kw["debounce_s"]))
        return "rebuilt"

    monkeypatch.setattr(code_graph, "ensure", fake_ensure)

    async def two():
        return await asyncio.gather(
            manager.code_graph_fresh(r.id), manager.code_graph_fresh(r.id)
        )

    assert asyncio.run(two()) == ["rebuilt", "rebuilt"]
    assert calls == [(wt, 30)]
    # a run with no worktree: nothing to build
    r2 = core.create_run(task.id, "claude", "build", "claude-a", "", "b")
    assert asyncio.run(manager.code_graph_fresh(r2.id)) == "none"
