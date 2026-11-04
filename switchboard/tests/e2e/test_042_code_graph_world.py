"""042 Task 4, the E2E world (addendum 2026-11-04): the daemon as app.build
wires it, a real git repo and worktree, a fake graphify (a shell builder
that writes graph.json and counts builds; a stub server binary).

1. a registered repo in graph mode is pinned at daemon start;
2. a builder run's spec carries the pinned `code_graph` server, which the
   real loader verifies and records as loaded (runs.code_graph = 1);
3. a content change triggers exactly one rebuild under the lock;
4. a reviewer run and the orchestrator's scope do not load it;
5. a missing graphify degrades to "no graph": the loader skips it with a
   `code_graph_unavailable` event and doctor's line says what to install.
"""

import asyncio
import subprocess

from fastapi.testclient import TestClient

from switchboard import doctor
from switchboard.app import build
from switchboard.core import code_graph, mcp_installs, mcp_pins, worktrees
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

BUILDER = """#!/bin/sh
echo build >> "{log}"
mkdir -p "$3/graphify-out"
echo '{{"nodes": []}}' > "$3/graphify-out/graph.json"
"""


class Events:
    def __init__(self, manager):
        self.manager = manager

    async def record_runtime_event(self, run_id, kind, data):
        await self.manager.record_runtime_event(run_id, kind, data)


def test_code_graph_world(config, tmp_path):
    repo = make_repo(config.repos[0].path)
    config.repos[0].code_graph = True
    opt = tmp_path / "opt"
    opt.mkdir()
    server, builder, log = opt / "graphify-mcp", opt / "graphify", tmp_path / "b.log"
    server.write_text("#!/bin/sh\n")
    builder.write_text(BUILDER.format(log=log))
    builder.chmod(0o755)
    cg = config.settings.code_graph
    cg.server, cg.builder, cg.rebuild_debounce_s = server, builder, 0

    app, manager = build(config, runtimes={"claude": FakeRuntime()})
    with TestClient(app) as client:
        core = manager.core
        # 1. pinned at start, graphify-out/ excluded
        pin = mcp_pins.live_pins(core, "@code_graph:app", "claude")["code_graph"]
        assert pin.command_path == str(server)
        assert "graphify-out/" in (repo.path / ".git/info/exclude").read_text()

        # 2. a builder run gets it, verified by the one loader
        task = core.create_task("t", "app")
        wt, branch = worktrees.ensure_worktree(
            config.repos[0], config.settings.worktree_root, task.id
        )
        r = core.create_run(task.id, "claude", "build", "claude-a", str(wt), branch)
        spec = manager._spec(r)
        assert spec.code_graph == wt
        rt = ClaudeRuntime.__new__(ClaudeRuntime)
        rt.callbacks = Events(manager)
        loaded = client.portal.call(rt._installed_servers, spec)
        assert list(loaded) == ["code_graph"]
        assert loaded["code_graph"]["env"] == {"GRAPHIFY_BACKEND": "none"}
        assert core.get_run(r.id).code_graph == 1

        # 3. first call builds; no change: fresh; a change: one rebuild
        fresh = client.portal.call
        assert fresh(manager.code_graph_fresh, r.id) == "rebuilt"
        assert fresh(manager.code_graph_fresh, r.id) == "fresh"
        (wt / "new.py").write_text("def f():\n    return 1\n")
        assert fresh(manager.code_graph_fresh, r.id) == "rebuilt"
        assert fresh(manager.code_graph_fresh, r.id) == "fresh"
        assert log.read_text().splitlines() == ["build", "build"]
        status = subprocess.run(
            ["git", "status", "--porcelain"], cwd=wt, capture_output=True, text=True
        ).stdout
        assert "new.py" in status and "graphify-out" not in status

        # 4. a reviewer, and the orchestrator's scope, get none
        review = core.create_task("r", "app", mode="review")
        rr = core.create_run(review.id, "claude", "review", "claude-a", str(wt), "b")
        assert manager._spec(rr).code_graph is None
        got, _ = asyncio.run(mcp_installs.load(core, config, "@orchestrator"))
        assert got == []

        # 5. graphify gone: the run's spec still builds, the loader skips the
        # server quietly, doctor says what to install
        server.unlink()
        r2 = core.create_run(task.id, "claude", "build", "claude-b", str(wt), branch)
        spec2 = manager._spec(r2)
        assert client.portal.call(rt._installed_servers, spec2) == {}
        kinds = [e["kind"] for e in core.events_for("run", r2.id)]
        assert "run.runtime.code_graph_unavailable" in kinds
        assert core.get_run(r2.id).code_graph == 0
        line = doctor.code_graph_check(config)
        assert line.ok and line.warn and "no graph" in line.detail
        assert code_graph.INSTALL_HINT in line.detail


def test_doctor_line(config, tmp_path):
    assert doctor.code_graph_check(config).detail.startswith("on; no repo")
    config.repos[0].code_graph = True
    server = tmp_path / "opt" / "graphify-mcp"
    server.parent.mkdir()
    server.write_text("#!/usr/bin/python3\n")
    builder = tmp_path / "opt" / "graphify"
    builder.write_text("#!/bin/sh\n")
    cg = config.settings.code_graph
    cg.server, cg.builder = server, builder
    ok = doctor.code_graph_check(config, probe=lambda py: (True, "0.9.32"))
    assert ok.ok and not ok.warn and "graphifyy 0.9.32" in ok.detail
    bad = doctor.code_graph_check(
        config, probe=lambda py: (False, "ModuleNotFoundError: No module named 'mcp'")
    )
    assert bad.warn and "cannot serve" in bad.detail and "mcp" in bad.detail
    cg.enabled = False
    assert doctor.code_graph_check(config).detail.startswith("off")
