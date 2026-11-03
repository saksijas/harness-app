"""049 Task 1: the mcp_installs table, the secrets file and `pin_one`.

Failure modes, written before the code:
1. a scope key does not round-trip, so an install loads into the wrong scope;
2. two open installs of one (scope, name) are stored (two live pins later);
3. a terminal install moves on (a denied install gets approved);
4. the secrets file or its directory is readable by others;
5. a secret value lands in a database column;
6. the sandbox does not deny the secrets directory;
7. pinning one server supersedes the scope's other servers;
8. the rebuilt ServerDef lacks its values (the pin then never matches).
"""

import os
import stat
from pathlib import Path

import pytest

from switchboard.core import mcp_installs as mi
from switchboard.core import mcp_pins
from switchboard.core.mcp_pins import ServerDef

URL_DEF = {
    "transport": "http",
    "command": None,
    "args": [],
    "url": "https://mcp.example.com/mcp",
    "env_keys": [],
    "cwd": None,
    "header_keys": ["Authorization"],
    "extra": {},
}


def draft(core, name="sentry", scope=mi.SCOPE_ORCHESTRATOR, **kw):
    return mi.create(
        core,
        scope=scope,
        name=name,
        action="install",
        definition=kw.pop("definition", URL_DEF),
        package=None,
        message_id="m1",
        **kw,
    )


def test_scope_keys_roundtrip():
    assert mi.scope_key("orchestrator") == "@orchestrator"
    for kind in ("jam", "builders"):
        key = mi.scope_key(kind, "app")
        assert key == f"@{kind}:app"
        assert mi.parse_scope(key) == (kind, "app")
    assert mi.parse_scope("@orchestrator") == ("orchestrator", None)
    assert mi.scope_label("@jam:app") == "jams on app"
    for bad in ("@jam:", "app", "@other:x"):
        with pytest.raises(mi.InstallError):
            mi.parse_scope(bad)
    with pytest.raises(mi.InstallError):
        mi.scope_key("jam")


def test_one_open_row_per_scope_name(core):
    first = draft(core)
    with pytest.raises(mi.InstallError, match="already waiting"):
        draft(core)
    # another scope or another name is fine
    draft(core, scope="@jam:app")
    draft(core, name="linear")
    # a terminal row frees the slot
    mi.set_state(core, first.id, "denied")
    assert draft(core).state == "needs_secrets"


def test_transition_table(core):
    row = draft(core)
    row = mi.set_state(core, row.id, "probing")
    row = mi.set_state(core, row.id, "ready", tools=[{"name": "a", "read_only": True}])
    assert row.tools == [{"name": "a", "read_only": True}]
    assert mi.set_state(core, row.id, "active").state == "active"
    denied = draft(core, name="other")
    mi.set_state(core, denied.id, "denied")
    with pytest.raises(mi.WrongState):
        mi.set_state(core, denied.id, "active")
    with pytest.raises(mi.WrongState):
        mi.set_state(core, draft(core, name="third").id, "active")


def test_name_rules(core):
    for bad in ("Sentry", "switchboard", "switchboard_worker", "-x", "a" * 41, ""):
        with pytest.raises(mi.InstallError):
            draft(core, name=bad)


def test_secrets_file_mode_0600_dir_0700(config):
    mi.write_secrets(config, "mi_abc", {"TOKEN": "sk-live-123"})
    path = config.settings.mcp_secrets_dir / "mi_abc.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert mi.read_secrets(config, "mi_abc") == {"TOKEN": "sk-live-123"}
    mi.write_secrets(config, "mi_abc", {"TOKEN": "sk-live-456"})
    assert mi.read_secrets(config, "mi_abc") == {"TOKEN": "sk-live-456"}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["mi_abc.json"]
    assert mi.read_secrets(config, "mi_def") == {}
    with pytest.raises(ValueError):
        mi.write_secrets(config, "../x", {})


def test_secrets_file_never_follows_a_symlink(config, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text('{"TOKEN": "planted"}')
    config.settings.mcp_secrets_dir.mkdir(mode=0o700, parents=True)
    os.symlink(target, config.settings.mcp_secrets_dir / "mi_abc.json")
    with pytest.raises(OSError):
        mi.read_secrets(config, "mi_abc")


def test_secrets_never_in_db(core, config):
    row = draft(core)
    mi.write_secrets(config, row.id, {"Authorization": "Bearer sk-live-123"})
    mi.set_state(core, row.id, "probing")
    mi.set_state(core, row.id, "ready", hashes={"env_sha256": "x"})
    for table in ("mcp_installs", "events", "mcp_pins"):
        for r in core.conn.execute(f"SELECT * FROM {table}"):
            assert "sk-live-123" not in repr(tuple(r)), table


def test_secrets_dir_is_in_the_denied_state_dir(config):
    # Plan E5: the secrets live in the state dir, which home confinement
    # denies to every sandboxed command (laptop) and the worker user cannot
    # read (a server: 0700, daemon-owned); not a separate deny entry, which
    # would refuse a repo whose path holds the state dir.
    from switchboard.runtimes.home_confine import home_confinement

    state = config.settings.db_path.parent
    assert config.settings.mcp_secrets_dir.parent == state
    assert config.settings.mcp_packages_dir.parent == state
    home = home_confinement(config)
    assert home is None or state in home.deny or state.resolve() in home.deny


def _def(name: str, url: str) -> ServerDef:
    return ServerDef(name, "http", None, (), url, {}, None)


def test_pin_one_keeps_other_names(core, tmp_path):
    roots = (tmp_path / "wt",)
    a = mcp_pins.pin_one(
        core, "@orchestrator", "claude", _def("a", "https://a"), "op", roots=roots
    )
    b = mcp_pins.pin_one(
        core, "@orchestrator", "claude", _def("b", "https://b"), "op", roots=roots
    )
    live = mcp_pins.live_pins(core, "@orchestrator", "claude")
    assert set(live) == {"a", "b"}
    # unchanged: the same row
    again = mcp_pins.pin_one(
        core, "@orchestrator", "claude", _def("a", "https://a"), "op", roots=roots
    )
    assert again.id == a.id
    # changed: only a's row is superseded
    a2 = mcp_pins.pin_one(
        core, "@orchestrator", "claude", _def("a", "https://a2"), "op", roots=roots
    )
    live = mcp_pins.live_pins(core, "@orchestrator", "claude")
    assert live["a"].id == a2.id and live["b"].id == b.id
    # inside the caller's transaction
    with core.tx():
        mcp_pins.pin_one(
            core, "@jam:app", "claude", _def("a", "https://a"), "op", roots=roots
        )
        mcp_pins.unpin(core, "@orchestrator", "claude", "b", "op")
    assert set(mcp_pins.live_pins(core, "@orchestrator", "claude")) == {"a"}
    assert set(mcp_pins.live_pins(core, "@jam:app", "claude")) == {"a"}


def test_server_def_fills_values(core, config):
    stdio = {
        "transport": "stdio",
        "command": "/usr/bin/true",
        "args": ["--x"],
        "url": None,
        "env_keys": ["TOKEN"],
        "cwd": None,
        "header_keys": [],
        "extra": {},
    }
    row = draft(core, definition=stdio)
    assert mi.server_def(config, row).env == {}
    mi.write_secrets(config, row.id, {"TOKEN": "v", "OTHER": "ignored"})
    d = mi.server_def(config, row)
    assert d == ServerDef(
        "sentry", "stdio", "/usr/bin/true", ("--x",), None, {"TOKEN": "v"}, None
    )
    assert mcp_pins.canonical(d) == stdio
    assert mi.filled_keys(config, row) == {"TOKEN"}
    assert Path(mi.secrets_dir(config)).name == "mcp-secrets"
