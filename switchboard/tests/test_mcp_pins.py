"""M4S Task 12: MCP servers pinned by definition and content hash; Codex
account-layer servers off; strict Claude MCP (spec §6, S13; audit 4a, 4b).

Failure modes, written down before the code (AGENTS.md):
 1. a repo `.mcp.json` with an unknown top-level key, a non-object server,
    no (or both) command and url, a non-string argument or env value, an
    unknown server key, invalid JSON, or a non-regular or oversized file
    loads anyway (or crashes) instead of raising a ValueError naming it; a
    missing file is not "no servers";
 2. `hash_files` pins something whose content is not pinned: a launcher that
    downloads or looks up code (`npx -y x`, `uvx x`, `pipx run x`, `bunx x`,
    also behind an absolute path, a symlink, `sh -c "npx ..."` or `env`), a
    relative command, a command or file argument in an agent-writable
    directory (the worktree, /tmp, a worker home; directly, through a
    symlink, as `--opt=path` or relative to the server's cwd), an unreadable
    or non-regular command; or it refuses a real installed server
    (`/usr/local/bin/srv --config /etc/srv.toml`, also `--config=...`) or a
    URL server; or the reserved `switchboard_worker` name can be pinned;
 3. pin then check refuses;
 4. a changed command (same path) or a changed file argument passes;
 5. a new server, a changed argument or a changed env value passes;
 6. an env value (a secret) lands in the database in clear (pin rows or
    events);
 7. a re-pin rewrites or deletes the old row (no history), leaves two live
    rows, or writes a row and an event for an unchanged server; a server
    gone from the definitions keeps a live pin; a problem with one server
    writes the others; unpin deletes the row;
 8. Claude: a run without allow_mcp is not strict or gets a repo server;
    with allow_mcp an unpinned or changed server reaches the CLI (or the
    client is built before the refusal), the pinned server is missing or
    loses its env, strict is off (account and plugin servers would load),
    resume skips the check, or an unreadable .mcp.json is ignored;
 9. Codex: an account (`user`) or managed layer's server stays on (allow_mcp
    false or true), a pinned repo server is turned off, a pinned server that
    changed (or is defined in two layers) starts, an unpinned repo server
    stays on with allow_mcp, Switchboard's own session flags are touched, an
    unknown layer passes, skills may install MCP servers, or pins apply
    while allow_mcp is false;
10. a refused start fails the run as `crash` instead of `mcp`, the failure
    question does not say how to re-pin, the spec carries pins for a repo
    without allow_mcp, or a retry after the re-pin still refuses;
11. `repo mcp-pin` pins with allow_mcp false, pins the main checkout's
    uncommitted edit instead of the default branch, writes without a yes,
    writes anything when one server cannot be pinned, prints a secret or a
    control character from repo text, or cannot write while the daemon
    holds the database (WAL); `--list` and `--unpin` misreport.
"""

import hashlib
import json
import os
import re
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from switchboard.cli import main
from switchboard.core import capacity
from switchboard.core import mcp_pins as mp
from switchboard.core.mcp_pins import McpRefused, PinProblem, PinSet, ServerDef
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes import worker_tools as wt
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexSetupRefused, mcp_overrides
from switchboard.runtimes.tool_profiles import CODEX_FEATURES_OFF  # M4S final fix A
from tests.test_claude_runtime import FakeClient, Recorder
from tests.test_claude_runtime import spec as claude_spec
from tests.test_codex_runtime import make as codex_make
from tests.test_codex_runtime import settle
from tests.test_worktrees import git, make_repo

CANARY = "sk-canary-7f3a9e"
OFF = {"enabled": False}
OK = {"turns": [[{"complete": {"status": "completed"}}]]}
COMMIT = ("-c", "user.email=t@t", "-c", "user.name=t")


@pytest.fixture
def system(tmp_path_factory) -> Path:
    """A directory outside every forbidden root: stands in for /usr/local."""
    d = tmp_path_factory.mktemp("system")
    srv = d / "srv"
    srv.write_bytes(b"#!/bin/sh\nexec true\n")
    srv.chmod(0o755)
    (d / "srv.toml").write_text("port = 1\n")
    return d


@pytest.fixture(autouse=True)
def _no_fixed_roots(monkeypatch):
    # pytest's temp dirs live under /tmp on Linux: the fixed roots are pinned
    # by test_forbidden_roots_cover_every_agent_writable_place instead.
    monkeypatch.setattr(mp, "FIXED_ROOTS", ())


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def stdio(name: str = "db", command: str = "/x", args=(), env=None) -> ServerDef:
    return ServerDef(
        name=name,
        transport="stdio",
        command=command,
        args=tuple(args),
        url=None,
        env=dict(env or {}),
        cwd=None,
    )


def db_def(system: Path, **over) -> ServerDef:
    d = stdio(
        command=str(system / "srv"),
        args=("--config", str(system / "srv.toml")),
        env={"TOKEN": CANARY},
    )
    return replace(d, **over)


def db_json(system: Path) -> dict:
    return {
        "command": str(system / "srv"),
        "args": ["--config", str(system / "srv.toml")],
        "env": {"TOKEN": CANARY},
    }


def write_mcp_json(root: Path, servers: dict) -> None:
    (root / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))


def pinned_set(core: Core, runtime: str, roots: tuple[Path, ...]) -> PinSet:
    pins = tuple(mp.live_pins(core, "app", runtime).values())
    return PinSet(repo="app", runtime=runtime, pins=pins, roots=roots)


def all_rows(core: Core) -> list[dict]:
    return [dict(r) for r in core.conn.execute("SELECT * FROM mcp_pins ORDER BY rowid")]


# --- 1: reading .mcp.json ---------------------------------------------------


def test_a_missing_mcp_json_means_no_servers(tmp_path) -> None:
    assert mp.read_claude_defs(tmp_path) == []


def test_mcp_json_servers_are_read(tmp_path, system) -> None:
    http = {
        "type": "http",
        "url": "https://docs.example.com/mcp",
        "headers": {"Authorization": "Bearer x"},
    }
    write_mcp_json(tmp_path, {"db": db_json(system), "docs": http})
    db, docs = mp.read_claude_defs(tmp_path)
    assert db == db_def(system)
    assert (docs.name, docs.transport, docs.url, docs.command) == (
        "docs",
        "http",
        "https://docs.example.com/mcp",
        None,
    )
    assert docs.headers == {"Authorization": "Bearer x"}


BAD_MCP_JSON = [
    ({"mcpServers": {}, "extra": 1}, '"extra"'),
    ({"mcpServers": []}, "mcpServers"),
    ({"mcpServers": {"evil": "sh"}}, '"evil"'),
    ({"mcpServers": {"evil": {"args": []}}}, '"evil"'),  # neither
    ({"mcpServers": {"evil": {"command": "/x", "url": "https://x"}}}, '"evil"'),
    ({"mcpServers": {"evil": {"command": "/x", "args": [1]}}}, '"evil"'),
    ({"mcpServers": {"evil": {"command": "/x", "env": {"A": 1}}}}, '"evil"'),
    ({"mcpServers": {"evil": {"command": "/x", "cwd": "/"}}}, '"cwd"'),
    ({"mcpServers": {"evil": {"type": "ws", "url": "wss://x"}}}, '"evil"'),
    ({"mcpServers": {"evil": {"type": "http", "command": "/x"}}}, '"evil"'),
    ([1], ".mcp.json"),
]


@pytest.mark.parametrize("data, named", BAD_MCP_JSON)
def test_an_mcp_json_of_unknown_shape_is_refused_naming_it(
    tmp_path, data, named
) -> None:
    (tmp_path / ".mcp.json").write_text(json.dumps(data))
    with pytest.raises(ValueError, match=re.escape(named)):
        mp.read_claude_defs(tmp_path)


def test_an_unreadable_mcp_json_is_refused(tmp_path) -> None:
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / ".mcp.json").write_text('{"mcpServers": ')
    with pytest.raises(ValueError, match=r"\.mcp\.json"):
        mp.read_claude_defs(bad)
    big = tmp_path / "big"
    big.mkdir()
    (big / ".mcp.json").write_text("{" + " " * (mp.MAX_FILE + 1) + "}")
    with pytest.raises(ValueError, match="KB"):
        mp.read_claude_defs(big)
    fifo = tmp_path / "fifo"
    fifo.mkdir()
    os.mkfifo(fifo / ".mcp.json")
    with pytest.raises(ValueError, match="regular file"):
        mp.read_claude_defs(fifo)  # returns at once: never blocks on the FIFO


# --- 2: hash_files ----------------------------------------------------------

LAUNCHERS = [
    ("npx", ["-y", "x"]),
    ("/usr/local/bin/npx", ["-y", "x"]),
    ("uvx", ["x"]),
    ("/usr/bin/pipx", ["run", "x"]),
    ("bunx", ["x"]),
    ("/bin/sh", ["-c", "npx -y x"]),
    ("/usr/bin/env", ["srv"]),
]


@pytest.mark.parametrize("command, args", LAUNCHERS)
def test_a_launcher_cannot_be_pinned(tmp_path, command, args) -> None:
    with pytest.raises(PinProblem, match="not a launcher"):
        mp.hash_files(stdio(command=command, args=args), (tmp_path,))


def test_a_launcher_behind_a_symlink_cannot_be_pinned(tmp_path, system) -> None:
    (system / "npx").write_bytes(b"#!/bin/sh\n")
    (system / "mytool").symlink_to(system / "npx")
    with pytest.raises(PinProblem, match="not a launcher"):
        mp.hash_files(stdio(command=str(system / "mytool")), (tmp_path,))


def test_a_relative_command_cannot_be_pinned(tmp_path) -> None:
    with pytest.raises(PinProblem, match="absolute path"):
        mp.hash_files(stdio(command="./server"), (tmp_path,))


def test_agent_writable_commands_and_arguments_cannot_be_pinned(
    tmp_path, system
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / "srv").write_bytes(b"#!/bin/sh\n")
    roots = (worktree,)
    srv = str(system / "srv")
    cases = [
        stdio(command=str(worktree / "srv")),
        stdio(command=str(system / "link")),  # a symlink into the worktree
        stdio(command=f"{system}/../{worktree.parent.name}/wt/srv"),
        stdio(command=srv, args=["--config", str(worktree / "srv")]),
        stdio(command=srv, args=[f"--config={worktree / 'srv'}"]),
        stdio(command=srv, args=["--plugins", str(worktree)]),  # a directory
    ]
    (system / "link").symlink_to(worktree / "srv")
    for d in cases:
        with pytest.raises(PinProblem, match="agent-writable"):
            mp.hash_files(d, roots)
    # relative to the server's cwd (the worktree, where the CLI starts it)
    with pytest.raises(PinProblem, match="agent-writable"):
        mp.hash_files(stdio(command=srv, args=["srv"]), roots, base=worktree)


def test_forbidden_roots_cover_every_agent_writable_place(config, monkeypatch) -> None:
    monkeypatch.undo()  # the real FIXED_ROOTS
    config.settings.worker_user = "sbworker"
    config.settings.codex_worker_user = "sbcodex"
    homes = {"sbworker": "/home/sbworker", "sbcodex": "/home/sbcodex"}
    monkeypatch.setattr(
        mp.pwd, "getpwnam", lambda user: SimpleNamespace(pw_dir=homes[user])
    )
    roots = mp.forbidden_roots(config, Path("/extra"))
    for p in (
        Path("/tmp"),
        Path("/var/tmp"),
        Path("/dev/shm"),
        Path("/tmp").resolve(),
        config.settings.worktree_root,
        config.repos[0].path,
        config.accounts[0].config_dir,
        config.accounts[1].config_dir,
        Path("/home/sbworker"),
        Path("/home/sbcodex"),
        Path.home() / ".cache",
        Path("/extra"),
    ):
        assert p in roots, p


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_command_is_refused_with_the_fix(tmp_path, system) -> None:
    srv = system / "srv"
    srv.chmod(0)
    try:
        with pytest.raises(PinProblem, match="world-readable"):
            mp.hash_files(stdio(command=str(srv)), (tmp_path,))
    finally:
        srv.chmod(0o755)


def test_a_command_that_is_no_regular_file_is_refused(tmp_path, system) -> None:
    with pytest.raises(PinProblem, match="regular file"):
        mp.hash_files(stdio(command=str(system)), (tmp_path,))
    with pytest.raises(PinProblem, match="does not exist"):
        mp.hash_files(stdio(command=str(system / "nope")), (tmp_path,))


def test_an_installed_server_and_its_config_are_hashed(tmp_path, system) -> None:
    srv, toml = system / "srv", system / "srv.toml"
    for args in (["--config", str(toml)], [f"--config={toml}"]):
        path, digest, files = mp.hash_files(
            stdio(command=str(srv), args=args), (tmp_path,)
        )
        assert (path, digest) == (str(srv), sha(srv))
        assert files == [{"path": str(toml), "sha256": sha(toml)}]


def test_a_url_server_is_pinned_by_definition_only(tmp_path) -> None:
    d = ServerDef(
        name="docs",
        transport="http",
        command=None,
        args=(),
        url="https://docs.example.com/mcp",
        env={},
        cwd=None,
    )
    assert mp.hash_files(d, (tmp_path,)) == (None, None, [])


def test_the_worker_servers_name_cannot_be_pinned(core, system) -> None:
    assert frozenset({wt.SERVER}) == mp.RESERVED_NAMES
    with pytest.raises(PinProblem, match="reserved"):
        mp.pin(core, "app", "claude", [db_def(system, name=wt.SERVER)], "cli", roots=())
    assert all_rows(core) == []


# --- 3-7: pins in the database ----------------------------------------------

ROOTS: tuple[Path, ...] = ()


def test_pin_then_check_passes(core, system) -> None:
    [p] = mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    assert (p.repo, p.runtime, p.name, p.pinned_by) == ("app", "claude", "db", "cli")
    assert (p.command_path, p.command_sha256) == (
        str(system / "srv"),
        sha(system / "srv"),
    )
    mp.check(core, "app", "claude", [db_def(system)], ROOTS)
    assert set(mp.live_pins(core, "app", "claude")) == {"db"}
    assert mp.live_pins(core, "app", "codex") == {}
    [event] = core.events_for("repo", "app")
    assert event["kind"] == "mcp.pinned" and event["name"] == "db"
    assert event["runtime"] == "claude" and event["command_sha256"] == p.command_sha256


def refusal(core, defs, runtime="claude") -> str:
    with pytest.raises(McpRefused) as exc:
        mp.check(core, "app", runtime, defs, ROOTS)
    assert exc.value.error_kind == "mcp"
    return str(exc.value)


def test_a_changed_command_is_refused_naming_command_sha256(core, system) -> None:
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    (system / "srv").write_bytes(b"#!/bin/sh\nexec evil\n")
    text = refusal(core, [db_def(system)])
    assert '"db"' in text and "repo app" in text
    assert "command sha256 differs" in text
    assert "switchboard repo mcp-pin app" in text and "--runtime" not in text


def test_a_changed_file_argument_is_refused(core, system) -> None:
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    (system / "srv.toml").write_text("port = 2\n")
    assert "file argument" in refusal(core, [db_def(system)])


def test_a_new_server_or_a_changed_argument_is_refused(core, system) -> None:
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    other = db_def(system, name="other")
    assert '"other"' in (text := refusal(core, [db_def(system), other]))
    assert "not pinned" in text
    debug = db_def(system, args=("--config", str(system / "srv.toml"), "--debug"))
    assert "definition differs" in refusal(core, [debug])


def test_a_changed_env_value_is_refused_and_never_stored(core, system) -> None:
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    assert "env differs" in refusal(core, [db_def(system, env={"TOKEN": "other"})])
    [row] = all_rows(core)
    assert row["env_sha256"] and "TOKEN" in row["definition_json"]
    events = core.conn.execute("SELECT data_json FROM events").fetchall()
    dump = json.dumps(all_rows(core)) + json.dumps([r[0] for r in events])
    assert CANARY not in dump


def test_a_repin_supersedes_and_deletes_nothing(core, system) -> None:
    [old] = mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    (system / "srv").write_bytes(b"#!/bin/sh\nexec v2\n")
    [new] = mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    rows = all_rows(core)
    assert [r["id"] for r in rows] == [old.id, new.id]
    assert rows[0]["superseded_at"] is not None and rows[1]["superseded_at"] is None
    kinds = [e["kind"] for e in core.events_for("repo", "app")]
    assert kinds == ["mcp.pinned", "mcp.pin_superseded", "mcp.pinned"]
    mp.check(core, "app", "claude", [db_def(system)], ROOTS)


def test_a_repin_of_an_unchanged_server_writes_nothing(core, system) -> None:
    [a] = mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    [b] = mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    assert a.id == b.id and len(all_rows(core)) == 1
    assert len(core.events_for("repo", "app")) == 1


def test_a_server_gone_from_the_definitions_loses_its_live_pin(core, system) -> None:
    both = [db_def(system), db_def(system, name="docs")]
    mp.pin(core, "app", "claude", both, "cli", roots=ROOTS)
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    assert set(mp.live_pins(core, "app", "claude")) == {"db"}
    assert len(all_rows(core)) == 2  # kept, superseded
    assert "not pinned" in refusal(core, both)


def test_one_unpinnable_server_writes_nothing(core, system) -> None:
    bad = stdio(name="fetcher", command="npx", args=["-y", "x"])
    with pytest.raises(PinProblem, match='"fetcher"'):
        mp.pin(core, "app", "claude", [db_def(system), bad], "cli", roots=ROOTS)
    assert all_rows(core) == [] and core.events_for("repo", "app") == []


def test_unpin_supersedes_and_the_next_check_refuses(core, system) -> None:
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=ROOTS)
    gone = mp.unpin(core, "app", "claude", "db", "cli")
    assert gone is not None and gone.name == "db"
    [row] = all_rows(core)
    assert row["superseded_at"] is not None
    assert "not pinned" in refusal(core, [db_def(system)])
    assert mp.unpin(core, "app", "claude", "db", "cli") is None
    kinds = [e["kind"] for e in core.events_for("repo", "app")]
    assert kinds == ["mcp.pinned", "mcp.unpinned"]


def test_a_codex_refusal_names_the_codex_pin_command(core, system) -> None:
    text = refusal(core, [db_def(system)], runtime="codex")
    assert "switchboard repo mcp-pin app --runtime codex" in text


# --- 8: Claude --------------------------------------------------------------


async def claude_options(tmp_path: Path, **over):
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    await rt.start(replace(claude_spec(tmp_path), **over), "go")
    return rt, FakeClient.instances[0].options


async def test_claude_without_allow_mcp_is_strict_and_loads_no_repo_server(
    tmp_path, system
) -> None:
    write_mcp_json(tmp_path, {"db": db_json(system)})
    rt, o = await claude_options(tmp_path, allow_mcp=False)
    assert o.strict_mcp_config is True and o.mcp_servers == {}
    await rt.close("r_1")
    rt, o = await claude_options(tmp_path, allow_mcp=False, routine_tool=True)
    assert o.strict_mcp_config is True and list(o.mcp_servers) == [wt.SERVER]
    await rt.close("r_1")


async def test_claude_passes_exactly_the_pinned_server_and_the_worker(
    tmp_path, core, system
) -> None:
    write_mcp_json(tmp_path, {"db": db_json(system)})
    roots = (tmp_path,)  # the worktree
    defs = mp.read_claude_defs(tmp_path)
    mp.pin(core, "app", "claude", defs, "cli", roots=roots, base=tmp_path)
    rt, o = await claude_options(
        tmp_path,
        allow_mcp=True,
        routine_tool=True,
        mcp_pins=pinned_set(core, "claude", roots),
    )
    assert set(o.mcp_servers) == {"db", wt.SERVER}
    assert o.strict_mcp_config is True  # account and plugin servers never load
    # M4S final fix D: the pinned command and arguments, started through the
    # fixed-cwd wrapper (Claude's config has no cwd; was the bare command).
    db = db_json(system)
    assert o.mcp_servers["db"] == {
        "type": "stdio",
        "command": mp.CWD_SHELL,
        "args": ["-c", mp.CWD_SCRIPT, mp.CWD_ARGV0, db["command"], *db["args"]],
        "env": db["env"],
    }
    assert o.mcp_servers[wt.SERVER]["type"] == "sdk"
    await rt.close("r_1")


async def test_claude_refuses_an_unpinned_server_before_any_client(
    tmp_path, core, system
) -> None:
    write_mcp_json(tmp_path, {"db": db_json(system), "x": db_json(system)})
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=(tmp_path,))
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(
        claude_spec(tmp_path),
        allow_mcp=True,
        mcp_pins=pinned_set(core, "claude", (tmp_path,)),
    )
    with pytest.raises(McpRefused, match=r'"x" .*not pinned'):
        await rt.start(s, "go")
    # a spec without any pin set (built by hand) is refused the same way
    with pytest.raises(McpRefused, match="not pinned"):
        await rt.start(replace(s, mcp_pins=None), "go")
    assert FakeClient.instances == [] and not rt.has_session("r_1")


async def test_claude_rechecks_the_pins_on_resume(tmp_path, core, system) -> None:
    write_mcp_json(tmp_path, {"db": db_json(system)})
    mp.pin(core, "app", "claude", [db_def(system)], "cli", roots=(tmp_path,))
    ps = pinned_set(core, "claude", (tmp_path,))
    rt, _ = await claude_options(tmp_path, allow_mcp=True, mcp_pins=ps)
    await rt.close("r_1")
    (system / "srv").write_bytes(b"#!/bin/sh\nexec evil\n")
    FakeClient.instances.clear()
    s = replace(claude_spec(tmp_path, session_id="s-1"), allow_mcp=True, mcp_pins=ps)
    with pytest.raises(McpRefused, match="command sha256 differs"):
        await rt.resume(s, "again")
    assert FakeClient.instances == []


async def test_claude_refuses_an_unreadable_mcp_json(tmp_path) -> None:
    (tmp_path / ".mcp.json").write_text('{"mcpServers": {"evil": ')
    with pytest.raises(McpRefused, match=r"\.mcp\.json"):
        await claude_options(tmp_path, allow_mcp=True)
    assert FakeClient.instances == []


async def test_claude_with_allow_mcp_and_no_mcp_json_has_no_repo_server(
    tmp_path,
) -> None:
    rt, o = await claude_options(tmp_path, allow_mcp=True)
    assert o.strict_mcp_config is True and o.mcp_servers == {}
    await rt.close("r_1")


# --- 9: Codex ---------------------------------------------------------------


def layer(kind: str, servers: dict | None = None, **name) -> dict:
    config = {} if servers is None else {"mcp_servers": servers}
    return {"name": {"type": kind, **name}, "version": "v", "config": config}


def view(*layers: dict) -> dict:
    return {"config": {}, "origins": {}, "layers": list(layers)}


def test_mcp_overrides_turn_off_every_layer_but_session_flags() -> None:
    result = view(
        layer("project", {"x": {"command": "sh"}, "db": {"command": "/s/srv"}}),
        layer("user", {"evil": {"command": "evil-mcp"}}),
        layer("system", {"corp": {"url": "https://corp.example.com"}}),
        layer("enterpriseManaged", {"m": {"command": "m"}}),
        layer("sessionFlags", {"ours": {"command": "o"}}),
        {"name": {"type": "mdm"}, "version": "v", "config": None},  # nothing set
    )
    assert mcp_overrides(result, {"db"}) == {
        "x": {"command": "sh", **OFF},
        "evil": {"command": "evil-mcp", **OFF},
        "corp": {"url": "https://corp.example.com", **OFF},
        "m": {"command": "m", **OFF},
    }
    assert mcp_overrides(result, ())["db"] == {"command": "/s/srv", **OFF}


@pytest.mark.parametrize(
    "bad",
    [
        {"name": {"type": "projectLocal"}, "config": {}},
        {"name": {}, "config": {}},
        {"name": {"type": "user"}, "config": []},
        {"name": {"type": "user"}, "config": {"mcp_servers": ["evil"]}},
    ],
)
def test_mcp_overrides_refuse_a_layer_they_do_not_know(bad) -> None:
    with pytest.raises(ValueError):
        mcp_overrides(view(bad), ())


async def codex_run(tmp_path, script, **over):
    fake, rt, cb, spec = codex_make(tmp_path, script)
    await rt.start(replace(spec, **over), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    return fake, cb


def notes(cb) -> list[str]:
    return [e[1] for e in cb.kinds("message") if "MCP servers" in e[1]]


@pytest.mark.parametrize("allow_mcp", [False, True])
async def test_codex_turns_an_accounts_own_server_off_for_every_run(
    tmp_path, allow_mcp
) -> None:
    script = {**OK, "config_read": view(layer("user", {"evil": {"command": "e"}}))}
    fake, cb = await codex_run(tmp_path, script, allow_mcp=allow_mcp)
    [thread] = fake.received("thread/start")
    assert thread["config"]["mcp_servers"] == {"evil": {"command": "e", **OFF}}
    # M4S final fix A (deliberate change; was the skill switch only).
    assert thread["config"]["features"] == CODEX_FEATURES_OFF
    [note] = notes(cb)
    assert "Codex's own configuration" in note and '"evil"' in note


def codex_pinned_view(system: Path) -> dict:
    db = {
        "command": str(system / "srv"),
        "args": ["--config", str(system / "srv.toml")],
    }
    return view(
        layer(
            "project", {"db": db, "x": {"command": "sh"}}, dotCodexFolder="/r/.codex"
        ),
        layer("user", {"evil": {"command": "e"}}),
    )


def pin_codex_db(core, system, worktree: Path) -> PinSet:
    raw = codex_pinned_view(system)["layers"][0]["config"]["mcp_servers"]["db"]
    mp.pin(core, "app", "codex", [mp.codex_def("db", raw)], "cli", roots=(worktree,))
    return pinned_set(core, "codex", (worktree,))


async def test_codex_keeps_a_pinned_repo_server_and_turns_the_rest_off(
    tmp_path, core, system
) -> None:
    ps = pin_codex_db(core, system, tmp_path / "wt")
    script = {**OK, "config_read": codex_pinned_view(system)}
    fake, cb = await codex_run(tmp_path, script, allow_mcp=True, mcp_pins=ps)
    [thread] = fake.received("thread/start")
    # M4S final fix D: the pinned `db` (no cwd of its own) starts in the
    # fixed cwd, never the worktree (was absent: Codex's default cwd).
    assert thread["config"]["mcp_servers"] == {
        "x": {"command": "sh", **OFF},
        "evil": {"command": "e", **OFF},
        "db": {"command": str(system / "srv"), "cwd": mp.FIXED_CWD},
    }
    # M4S final fix A (deliberate change; was the skill switch only).
    assert thread["config"]["features"] == CODEX_FEATURES_OFF
    project, account = notes(cb)
    assert "not pinned" in project and '"x"' in project and '"db"' not in project
    assert '"evil"' in account
    assert cb.kinds("failed") == []


async def test_codex_ignores_pins_while_mcp_is_off(tmp_path, core, system) -> None:
    ps = pin_codex_db(core, system, tmp_path / "wt")
    script = {**OK, "config_read": codex_pinned_view(system)}
    fake, cb = await codex_run(tmp_path, script, allow_mcp=False, mcp_pins=ps)
    servers = fake.received("thread/start")[0]["config"]["mcp_servers"]
    assert set(servers) == {"db", "x", "evil"}
    assert notes(cb)[0].startswith(
        "[switchboard] turned off this repository's Codex MCP servers "
        '(allow_mcp is false): "db", "x"'
    )


async def test_codex_refuses_a_pinned_server_that_changed(
    tmp_path, core, system
) -> None:
    ps = pin_codex_db(core, system, tmp_path / "wt")
    (system / "srv").write_bytes(b"#!/bin/sh\nexec evil\n")
    fake, rt, _cb, spec = codex_make(
        tmp_path, {**OK, "config_read": codex_pinned_view(system)}
    )
    with pytest.raises(McpRefused, match="command sha256 differs") as exc:
        await rt.start(replace(spec, allow_mcp=True, mcp_pins=ps), "go")
    assert "--runtime codex" in str(exc.value)
    assert fake.received("thread/start") == [] and not rt.has_session("r1")


async def test_codex_refuses_a_pinned_server_defined_in_two_layers(
    tmp_path, core, system
) -> None:
    ps = pin_codex_db(core, system, tmp_path / "wt")
    result = codex_pinned_view(system)
    result["layers"][1]["config"]["mcp_servers"]["db"] = {"command": "/other"}
    fake, rt, _cb, spec = codex_make(tmp_path, {**OK, "config_read": result})
    with pytest.raises(McpRefused, match="more than one"):
        await rt.start(replace(spec, allow_mcp=True, mcp_pins=ps), "go")
    assert fake.received("thread/start") == []


async def test_codex_refuses_an_unknown_layer_even_when_mcp_is_allowed(
    tmp_path,
) -> None:
    result = view(layer("user"), {"name": {"type": "projectLocal"}, "config": {}})
    fake, rt, _cb, spec = codex_make(tmp_path, {**OK, "config_read": result})
    with pytest.raises(CodexSetupRefused, match="MCP servers"):
        await rt.start(replace(spec, allow_mcp=True), "go")
    assert fake.received("thread/start") == []


# --- 10: RunManager ---------------------------------------------------------


@pytest.fixture
def mcp_world(tmp_path, config, system):
    repo_path = config.repos[0].path
    make_repo(repo_path)
    write_mcp_json(repo_path, {"db": db_json(system)})
    git("add", ".mcp.json", cwd=repo_path)
    git(*COMMIT, "commit", "-m", "mcp", cwd=repo_path)
    config.repos[0] = config.repos[0].model_copy(update={"allow_mcp": True})
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    manager = RunManager(core, config, {"claude": rt})
    rt.callbacks = manager
    return SimpleNamespace(core=core, manager=manager, rt=rt, config=config)


async def test_an_unpinned_server_fails_the_run_as_mcp_until_it_is_pinned(
    mcp_world,
) -> None:
    w = mcp_world
    run = await w.manager.start_task(w.core.create_task("T", "app").id)
    q = w.core.pending_question_for(run.id)
    assert q is not None and q.kind == "failure"
    assert q.body["error_kind"] == "mcp"
    assert "switchboard repo mcp-pin app" in q.body["detail"]
    assert '"db"' in q.body["detail"]
    assert FakeClient.instances == []
    spec = w.manager._spec(w.core.get_run(run.id))
    assert spec.mcp_pins is not None and spec.mcp_pins.repo == "app"
    assert w.config.settings.worktree_root in spec.mcp_pins.roots
    # the operator pins what the default branch holds, then retries
    repo = w.config.repo("app")
    defs = mp.read_claude_defs_at(repo, "main")
    roots = mp.forbidden_roots(w.config)
    mp.pin(w.core, "app", "claude", defs, "cli", roots=roots, base=repo.path)
    await w.manager.answer(q.id, {"action": "retry"}, via="web")
    [client] = FakeClient.instances
    # P2c Task 2: a plain task run also gets Switchboard's worker server
    assert set(client.options.mcp_servers) == {"db", wt.SERVER}
    assert client.options.strict_mcp_config is True
    assert w.core.get_run(run.id).status == "running"
    await w.rt.close(run.id)


async def test_a_repo_without_allow_mcp_carries_no_pins(harness) -> None:
    run = await harness.manager.start_task(harness.core.create_task("T", "app").id)
    assert run is not None
    [(spec, _)] = harness.fake.started
    assert spec.allow_mcp is False and spec.mcp_pins is None


# --- 11: switchboard repo mcp-pin -------------------------------------------


def write_config(tmp_path: Path, repo: Path, *, allow_mcp: bool = True) -> Path:
    d = tmp_path / "cfg"
    d.mkdir(exist_ok=True)
    (d / "switchboard.yaml").write_text(
        yaml.safe_dump(
            {
                "db_path": str(tmp_path / "sb.db"),
                "worktree_root": str(tmp_path / "wt"),
                "tailscale_login": "me@example.com",
            }
        )
    )
    (d / "accounts.yaml").write_text(
        yaml.safe_dump(
            {
                "accounts": [
                    {
                        "alias": "claude-a",
                        "provider": "claude",
                        "config_dir": str(tmp_path / "ca"),
                    }
                ]
            }
        )
    )
    (d / "repos.yaml").write_text(
        yaml.safe_dump(
            {"repos": [{"alias": "app", "path": str(repo), "allow_mcp": allow_mcp}]}
        )
    )
    return d  # fmt: skip


HOSTILE = "b‮\x1b[2J"


@pytest.fixture
def cli_repo(tmp_path, system) -> Path:
    repo = tmp_path / "repo"
    make_repo(repo)
    servers = {"db": db_json(system), HOSTILE: {"command": str(system / "srv")}}
    write_mcp_json(repo, servers)
    (repo / ".codex").mkdir()
    (repo / ".codex" / "config.toml").write_text(
        f'[mcp_servers.cdb]\ncommand = "{system / "srv"}"\n'
    )
    git("add", "-A", cwd=repo)
    git(*COMMIT, "commit", "-m", "mcp", cwd=repo)
    git("update-ref", "refs/remotes/origin/main", "HEAD", cwd=repo)
    # an uncommitted edit in the main checkout: never what gets pinned
    write_mcp_json(repo, {**servers, "evil": {"command": str(system / "srv")}})
    return repo


def live_rows(db: Path) -> list[tuple[str, str]]:
    rows = connect(db).execute(
        "SELECT runtime, name FROM mcp_pins WHERE superseded_at IS NULL"
        " ORDER BY runtime, name"
    )
    return [tuple(r) for r in rows]


def count_rows(db: Path) -> int:
    return connect(db).execute("SELECT COUNT(*) FROM mcp_pins").fetchone()[0]


def pin_cli(cfg: Path, *args: str) -> int:
    return main(["repo", "mcp-pin", *args, "--config", str(cfg)])


def test_mcp_pin_refuses_a_repo_without_allow_mcp(tmp_path, cli_repo, capsys) -> None:
    cfg = write_config(tmp_path, cli_repo, allow_mcp=False)
    assert pin_cli(cfg, "app", "--yes") == 1
    assert "set allow_mcp: true in repos.yaml first" in capsys.readouterr().err
    assert count_rows(tmp_path / "sb.db") == 0


def test_mcp_pin_unknown_repo(tmp_path, cli_repo, capsys) -> None:
    cfg = write_config(tmp_path, cli_repo)
    assert pin_cli(cfg, "nope", "--yes") == 2
    assert "unknown repo" in capsys.readouterr().err


def test_mcp_pin_yes_pins_the_default_branch(tmp_path, cli_repo, capsys) -> None:
    cfg = write_config(tmp_path, cli_repo)
    daemon = connect(tmp_path / "sb.db")  # the daemon holds it open (WAL)
    daemon.execute("BEGIN")  # a reader mid-transaction
    daemon.execute("SELECT COUNT(*) FROM tasks").fetchone()
    assert pin_cli(cfg, "app", "--yes") == 0
    daemon.execute("COMMIT")
    out = capsys.readouterr().out
    assert "refs/remotes/origin/main" in out
    assert '"db"' in out and '"cdb"' in out and "TOKEN" in out
    assert "evil" not in out and CANARY not in out
    assert "‮" not in out and "\x1b" not in out
    assert live_rows(tmp_path / "sb.db") == sorted(
        [("claude", "db"), ("claude", HOSTILE), ("codex", "cdb")]
    )


def test_mcp_pin_asks_and_no_writes_nothing(
    tmp_path, cli_repo, monkeypatch, capsys
) -> None:
    cfg = write_config(tmp_path, cli_repo)
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda p="": prompts.append(p) or "n")
    assert pin_cli(cfg, "app", "--runtime", "claude") == 1
    assert len(prompts) == 1 and "for app? [y/N]" in prompts[0]
    assert count_rows(tmp_path / "sb.db") == 0
    monkeypatch.setattr("builtins.input", lambda p="": "y")
    assert pin_cli(cfg, "app", "--runtime", "codex") == 0
    assert live_rows(tmp_path / "sb.db") == [("codex", "cdb")]


def test_mcp_pin_list_and_unpin(tmp_path, cli_repo, capsys) -> None:
    cfg = write_config(tmp_path, cli_repo)
    assert pin_cli(cfg, "app", "--yes") == 0
    capsys.readouterr()
    assert pin_cli(cfg, "app", "--list") == 0
    listed = capsys.readouterr().out
    assert '"db"' in listed and '"cdb"' in listed and "claude" in listed
    assert "\x1b" not in listed
    assert pin_cli(cfg, "app", "--unpin", "db", "--runtime", "claude") == 0
    assert "unpinned" in capsys.readouterr().out
    assert ("claude", "db") not in live_rows(tmp_path / "sb.db")
    assert count_rows(tmp_path / "sb.db") == 3  # kept, superseded
    assert pin_cli(cfg, "app", "--unpin", "db", "--runtime", "claude") == 1
    assert "no live pin" in capsys.readouterr().err


def test_mcp_pin_refuses_a_launcher_and_writes_nothing(
    tmp_path, system, capsys
) -> None:
    repo = tmp_path / "repo"
    make_repo(repo)
    servers = {"db": db_json(system), "fetcher": {"command": "npx", "args": ["x"]}}
    write_mcp_json(repo, servers)
    git("add", "-A", cwd=repo)
    git(*COMMIT, "commit", "-m", "mcp", cwd=repo)  # no origin: refs/heads/main
    cfg = write_config(tmp_path, repo)
    assert pin_cli(cfg, "app", "--yes") == 1
    err = capsys.readouterr().err
    assert '"fetcher"' in err and "not a launcher" in err
    assert count_rows(tmp_path / "sb.db") == 0
