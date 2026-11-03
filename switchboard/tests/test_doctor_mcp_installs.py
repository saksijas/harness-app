"""049 Task 11: doctor's `mcp installs` line.

Failure modes, written before the code:
1. an active install that would load is not listed (or listed as failing);
2. a binary changed since approve passes (the next session refuses it);
3. on a server, a url server whose host the scope's namespace does not
   allow is silent;
4. doctor prints a line (or fails) while nothing is installed.
"""

import asyncio

import pytest

from switchboard import doctor
from switchboard.core import mcp_installs as mi
from switchboard.core import mcp_pins
from switchboard.core.mcp_install_draft import Draft
from switchboard.core.mcp_pins import ServerDef
from switchboard.core.service import Core
from switchboard.core.store import connect


@pytest.fixture
def world(config, tmp_path):
    core = Core(connect(config.settings.db_path))

    async def prober(d):
        return [{"name": "search", "read_only": True}]

    installer = mi.McpInstaller(
        core, config, prober=prober, roots=(tmp_path / "worktrees",)
    )
    binary = tmp_path / "opt" / "srv"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    yield core, installer, binary
    core.conn.close()


def activate(installer, d, scope="@orchestrator"):
    row = installer.start(
        Draft(d.name, scope, mcp_pins.canonical(d), None, False), "m1"
    )
    row = asyncio.run(installer.advance(row.id))
    return installer.approve(row.id, "me")


def lines(config):
    monkey = (
        doctor.mp_roots_for_tests if hasattr(doctor, "mp_roots_for_tests") else None
    )
    assert monkey is None
    return {c.name: c for c in doctor._mcp_installs(config)}


@pytest.fixture(autouse=True)
def test_roots(monkeypatch, tmp_path):
    # pytest's tmp dirs may sit under /tmp (a fixed agent-writable root)
    monkeypatch.setattr(
        mcp_pins, "forbidden_roots", lambda config, *extra: (tmp_path / "worktrees",)
    )


def test_nothing_installed_no_line(config, world):
    assert doctor._mcp_installs(config) == []


def test_pass_lists_active(config, world):
    _core, installer, binary = world
    activate(installer, ServerDef("sentry", "stdio", str(binary), (), None, {}, None))
    got = lines(config)
    assert got["mcp installs"].ok
    assert "@orchestrator sentry: 1 tools, pinned 20" in got["mcp installs"].detail


def test_fail_on_changed_binary(config, world):
    _core, installer, binary = world
    activate(installer, ServerDef("sentry", "stdio", str(binary), (), None, {}, None))
    binary.write_text("#!/bin/sh\necho changed\n")
    got = lines(config)["mcp installs"]
    assert not got.ok and "changed since it was pinned" in got.detail
    assert "re-install it from chat" in got.detail


def test_warn_server_mode_hosts(config, world, monkeypatch):
    _core, installer, _binary = world
    activate(
        installer,
        ServerDef("far", "http", None, (), "https://mcp.far.example/mcp", {}, None),
    )
    config.settings.worker_user = "sbworker"
    monkeypatch.setattr(
        doctor, "_scope_hosts", lambda config, scope: frozenset({"api.anthropic.com"})
    )
    got = lines(config)
    assert got["mcp installs"].ok
    warn = got["mcp installs egress"]
    assert warn.warn and "@orchestrator far (mcp.far.example)" in warn.detail
    monkeypatch.setattr(
        doctor, "_scope_hosts", lambda config, scope: frozenset({"far.example"})
    )
    assert "mcp installs egress" not in lines(config)
