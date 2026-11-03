"""049 Task 5: the install state machine.

Failure modes, written before the code:
1. an install reaches `ready` without its values, or `active` without the
   operator's approve;
2. the binary or the secrets change between probe and approve and the pin
   is written anyway (Review Focus 2);
3. a re-pin leaves two live pins, or loses the old values;
4. a removal leaves the pin live;
5. an event carries a secret value; an error line does;
6. a check that was running when the daemon died hangs forever;
7. a denied install can still be approved (409).
"""

import asyncio
import json

import pytest

from switchboard.core import mcp_installs as mi
from switchboard.core import mcp_pins
from switchboard.core.mcp_install_draft import Draft
from switchboard.core.mcp_pins import ServerDef
from switchboard.core.mcp_probe import ProbeError

TOOLS = [{"name": "search", "read_only": True}, {"name": "write", "read_only": False}]


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def binary(tmp_path):
    path = tmp_path / "opt" / "sentry-mcp"
    path.parent.mkdir()
    path.write_text("#!/bin/sh\necho v1\n")
    path.chmod(0o755)
    return path


class Fakes:
    def __init__(self, tools=TOOLS):
        self.tools = tools
        self.probed: list[ServerDef] = []
        self.packaged: list[dict] = []
        self.error: Exception | None = None

    async def prober(self, d):
        self.probed.append(d)
        if self.error:
            raise self.error
        return list(self.tools)

    async def packager(self, config, install_id, name, package, *, env=None):
        self.packaged.append(package)
        return {
            **package,
            "version": package["version"] or "1.0.0",
            "dir": "/opt",
        }, ServerDef(name, "stdio", self.binary, (), None, dict(env or {}), None)


@pytest.fixture
def fakes(binary):
    f = Fakes()
    f.binary = str(binary)
    return f


@pytest.fixture
def installer(core, config, fakes, tmp_path):
    return mi.McpInstaller(
        core, config, prober=fakes.prober, packager=fakes.packager,
        roots=(tmp_path / "worktrees",),
    )  # fmt: skip


def stdio_draft(binary, name="sentry", scope="@orchestrator", env_keys=("TOKEN",)):
    d = ServerDef(
        name, "stdio", str(binary), (), None, dict.fromkeys(env_keys, ""), None
    )
    return Draft(name, scope, mcp_pins.canonical(d), None, False)


def to_active(installer, binary, value="sk-live-123", **kw):
    row = installer.start(stdio_draft(binary, **kw), "m1")
    if row.state == "needs_secrets":
        row = installer.save_secrets(row.id, {"TOKEN": value})
    row = run(installer.advance(row.id))
    assert row.state == "ready", row.probe_error
    return installer.approve(row.id, "me@example.com")


def test_flow_to_active(installer, core, binary, fakes):
    row = to_active(installer, binary)
    assert row.state == "active" and row.pin_id
    assert row.tools == TOOLS
    pin = mcp_pins.live_pins(core, "@orchestrator", "claude")["sentry"]
    assert pin.id == row.pin_id and pin.command_path == str(binary)
    assert fakes.probed[0].env == {"TOKEN": "sk-live-123"}
    assert mi.active(core, "@orchestrator") == [row]


def test_package_flow(installer, core, fakes):
    pkg = {"manager": "npm", "package": "sentry-mcp", "version": None, "args": []}
    definition = mcp_pins.canonical(ServerDef("s", "stdio", None, (), None, {}, None))
    row = installer.start(Draft("s", "@jam:app", definition, pkg, False), "m1")
    assert row.state == "installing"
    row = run(installer.advance(row.id))
    assert row.state == "ready" and row.package["version"] == "1.0.0"
    assert row.definition["command"] == fakes.binary
    assert installer.approve(row.id, "me").state == "active"


def test_needs_secrets_until_filled(installer, binary):
    row = installer.start(stdio_draft(binary, env_keys=("TOKEN", "ORG")), "m1")
    assert row.state == "needs_secrets"
    assert run(installer.advance(row.id)).state == "needs_secrets"
    with pytest.raises(mi.WrongState):
        installer.approve(row.id, "me")
    row = installer.save_secrets(row.id, {"TOKEN": "a"})
    assert row.state == "needs_secrets"
    with pytest.raises(mi.InstallError, match="not a key"):
        installer.save_secrets(row.id, {"OTHER": "x"})
    with pytest.raises(mi.InstallError, match="one line"):
        installer.save_secrets(row.id, {"ORG": "a\nb"})
    with pytest.raises(mi.InstallError, match="one line"):
        installer.save_secrets(row.id, {"ORG": "x" * (8 * 1024 + 1)})
    assert installer.save_secrets(row.id, {"ORG": "b"}).state == "probing"


def test_approve_refuses_changed_binary(installer, core, binary):
    row = installer.start(stdio_draft(binary), "m1")
    row = installer.save_secrets(row.id, {"TOKEN": "v"})
    row = run(installer.advance(row.id))
    binary.write_text("#!/bin/sh\necho evil\n")
    with pytest.raises(mi.WrongState, match="changed since it was checked"):
        installer.approve(row.id, "me")
    assert mi.get(core, row.id).state == "ready"
    assert mcp_pins.live_pins(core, "@orchestrator", "claude") == {}
    # the secrets file changes too
    row = run(installer.advance(installer.retry(row.id).id))
    mi.write_secrets(installer.config, row.id, {"TOKEN": "other"})
    with pytest.raises(mi.WrongState, match="changed since it was checked"):
        installer.approve(row.id, "me")
    binary.unlink()
    with pytest.raises(mi.WrongState, match="changed since it was checked"):
        installer.approve(row.id, "me")


def test_repin_supersedes_and_diff(installer, core, binary, fakes):
    first = to_active(installer, binary)
    fakes.tools = [
        {"name": "search", "read_only": True},
        {"name": "delete", "read_only": False},
    ]
    binary.write_text("#!/bin/sh\necho v2\n")
    again = installer.start(stdio_draft(binary, env_keys=("TOKEN", "ORG")), "m2")
    assert again.previous_id == first.id
    # TOKEN copied from the active install; ORG still missing
    assert mi.read_secrets(installer.config, again.id) == {"TOKEN": "sk-live-123"}
    assert again.state == "needs_secrets"
    again = installer.save_secrets(again.id, {"ORG": "acme"})
    again = run(installer.advance(again.id))
    diff = installer.diff(again)
    assert diff["keys_added"] == ["ORG"] and diff["keys_removed"] == []
    assert diff["tools_added"] == ["delete"] and diff["tools_removed"] == ["write"]
    done = installer.approve(again.id, "me")
    assert done.state == "active"
    assert mi.get(core, first.id).state == "superseded"
    live = mcp_pins.live_pins(core, "@orchestrator", "claude")
    assert list(live) == ["sentry"] and live["sentry"].id == done.pin_id
    assert installer.diff(first) is None


def test_remove_unpins(installer, core, binary):
    first = to_active(installer, binary)
    with pytest.raises(mi.InstallError, match="not installed"):
        installer.draft_remove("@orchestrator", "other", "m3")
    rm = installer.draft_remove("@orchestrator", "sentry", "m3")
    assert (rm.action, rm.state, rm.tools) == ("remove", "ready", TOOLS)
    with pytest.raises(mi.WrongState):
        installer.save_secrets(rm.id, {"TOKEN": "x"})
    done = installer.approve(rm.id, "me")
    assert done.state == "removed"
    assert mi.get(core, first.id).state == "removed"
    assert mcp_pins.live_pins(core, "@orchestrator", "claude") == {}
    assert mi.active(core, "@orchestrator") == []


def test_events_carry_no_values(installer, core, binary, fakes):
    to_active(installer, binary, value="sk-live-123")
    fakes.error = ProbeError("bad token sk-live-999")
    row = installer.start(stdio_draft(binary, name="other"), "m2")
    row = installer.save_secrets(row.id, {"TOKEN": "sk-live-999"})
    row = run(installer.advance(row.id))
    assert row.state == "failed" and row.probe_error == "bad token [redacted]"
    kinds = [r["kind"] for r in core.conn.execute("SELECT kind FROM events")]
    assert {"mcp_install.drafted", "mcp_install.ready", "mcp_install.approved",
            "mcp_install.failed", "mcp.pinned"} <= set(kinds)  # fmt: skip
    for table in ("events", "mcp_installs", "mcp_pins"):
        for r in core.conn.execute(f"SELECT * FROM {table}"):
            text = json.dumps([str(x) for x in tuple(r)])
            assert "sk-live-123" not in text and "sk-live-999" not in text, table


def test_restart_fails_inflight(installer, core, binary):
    row = installer.start(stdio_draft(binary, env_keys=()), "m1")
    assert row.state == "probing"
    assert installer.expire_on_start() == [row.id]
    row = mi.get(core, row.id)
    assert row.state == "failed" and "restarted" in row.probe_error
    assert installer.retry(row.id).state == "probing"


def test_wrong_state_409s(installer, binary):
    row = installer.start(stdio_draft(binary), "m1")
    installer.deny(row.id, "me")
    for call in (
        lambda: installer.approve(row.id, "me"),
        lambda: installer.deny(row.id, "me"),
        lambda: installer.retry(row.id),
        lambda: installer.discard(row.id, "me"),
        lambda: installer.save_secrets(row.id, {"TOKEN": "x"}),
    ):
        with pytest.raises(mi.WrongState):
            call()
    other = installer.start(stdio_draft(binary, name="two"), "m1")
    assert installer.discard(other.id, "me").state == "discarded"


def test_kick_runs_in_background(installer, core, binary):
    async def go():
        row = installer.start(stdio_draft(binary, env_keys=()), "m1")
        installer.kick(row.id)
        for _ in range(100):
            await asyncio.sleep(0.01)
            if mi.get(core, row.id).state == "ready":
                return True
        return False

    assert run(go())
