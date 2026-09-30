"""INFRA-511: standard MCP connectors in every generated launch config.

Entry point: ``ChannelLauncher.generate`` (composed with
``settings.standard_mcp_servers`` by ``runtime.build_channel_collaborators``
and both ``cli.py`` sites) writes ``channels/<session>.mcp.json``; the
``mcp-keychain-exec`` CLI subcommand is what the Notion entry runs when
Claude Code starts it. The Notion token lives only in a FAKE Keychain
here (a ``security`` stub on PATH or an injected reader) -- the real
Keychain is never touched.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError

from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelLauncher
from hermes_orchestrator.channel_names import (
    CHANNEL_SERVER_NAME,
    LEGACY_CHANNEL_SERVER_NAME,
    sole_control_server,
)
from hermes_orchestrator.channel_restore import config_matches
from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.hook_install import stable_launcher_path
from hermes_orchestrator.keychain import KeychainItemMissing
from hermes_orchestrator.standard_mcp import (
    KEYCHAIN_EXEC_COMMAND,
    KEYCHAIN_EXEC_UNAVAILABLE_EXIT,
    StandardMcpConfig,
    StandardMcpServer,
    keychain_exec,
    load_standard_mcp_servers,
)

SESSION = "5b0d7a52-4c1e-4a57-9a0e-3f7f2f1a9c11"
#: The fake Notion token. Every test asserts it appears nowhere on disk,
#: on any argv, or in any captured output -- only in the server's env.
SENTINEL = "ntn_SENTINEL0infra511do0not0leak0TOKEN"
SERVICE = "harness-mcp-notion"
ACCOUNT = "integration-token"

NOTION = StandardMcpServer(
    name="notion",
    command=("/opt/homebrew/bin/npx", "-y", "@notionhq/notion-mcp-server@2.5.2"),
    keychain_env={"NOTION_TOKEN": {"service": SERVICE, "account": ACCOUNT}},
)
PLAIN = StandardMcpServer(name="fetch", command=("/usr/local/bin/mcp-fetch", "--x"))


@pytest.fixture
def launch_env(tmp_path: Path):
    database = Database.open(tmp_path / "state.db")
    state_dir = tmp_path / "state"
    entry = tmp_path / "sidecar" / "main.js"
    entry.parent.mkdir()
    entry.write_text("// sidecar", encoding="utf-8")
    node = tmp_path / "bin" / "node"
    node.parent.mkdir()
    node.write_text("#!/bin/sh\n", encoding="utf-8")
    capabilities = ChannelCapabilities(database=database, state_dir=state_dir)

    def make(standard: tuple[StandardMcpServer, ...] | None) -> ChannelLauncher:
        kwargs = {} if standard is None else {"standard_servers": standard}
        return ChannelLauncher(
            state_dir=state_dir,
            capabilities=capabilities,
            sidecar_entry=entry,
            node_binary=node,
            **kwargs,
        )

    yield make, state_dir, entry, capabilities
    database.close()


def _generate(launcher: ChannelLauncher) -> Path:
    return launcher.generate(
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-b",
        generation=3,
    )


def _control_proof(document: object, state_dir: Path, entry: Path, caps) -> str | None:
    return config_matches(
        document,
        state_dir=state_dir,
        project_key="demo",
        cell_id="cell-demo",
        session_id=SESSION,
        profile_alias="max-b",
        surface_generation=3,
        canonical_entry_path=str(entry),
        capability_path=caps.path_for(SESSION),
    )


#: The fake Keychain's own store -- the one place the sentinel may live
#: on disk, standing in for the real Keychain database.
FAKE_KEYCHAIN_DIR = "fake-keychain"


def _scan_for_sentinel(root: Path) -> list[Path]:
    return [
        path
        for path in root.rglob("*")
        if path.is_file()
        and FAKE_KEYCHAIN_DIR not in path.relative_to(root).parts
        and SENTINEL.encode() in path.read_bytes()
    ]


def test_generated_config_has_every_standard_server_plus_harness_control(
    launch_env,
) -> None:
    make, state_dir, entry, caps = launch_env
    path = _generate(make((NOTION, PLAIN)))

    document = json.loads(path.read_text(encoding="utf-8"))
    servers = document["mcpServers"]
    assert set(servers) == {"notion", "fetch", CHANNEL_SERVER_NAME}
    # The Notion entry names the Keychain REFERENCE and runs the stable
    # deployed launcher's wrapper; no value is in the file.
    notion = servers["notion"]
    assert notion["type"] == "stdio"
    assert notion["command"] == str(stable_launcher_path(state_dir))
    assert notion["args"] == [
        KEYCHAIN_EXEC_COMMAND,
        "--server",
        "notion",
        "--secret-env",
        f"NOTION_TOKEN={SERVICE}:{ACCOUNT}",
        "--",
        "/opt/homebrew/bin/npx",
        "-y",
        "@notionhq/notion-mcp-server@2.5.2",
    ]
    assert "env" not in notion
    assert servers["fetch"] == {
        "type": "stdio",
        "command": "/usr/local/bin/mcp-fetch",
        "args": ["--x"],
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # harness-control is intact: the restore/adoption proof still holds
    # field by field, and the control server is found beside the others.
    assert _control_proof(document, state_dir, entry, caps) is None
    assert sole_control_server(servers)[0] == CHANNEL_SERVER_NAME


def test_empty_standard_list_is_byte_identical_to_the_pre_infra511_config(
    launch_env,
) -> None:
    make, *_ = launch_env
    before = _generate(make(None)).read_bytes()
    after = _generate(make(())).read_bytes()
    assert before == after
    assert list(json.loads(after)["mcpServers"]) == [CHANNEL_SERVER_NAME]


def test_surviving_seat_adoption_reads_identity_through_standard_servers(
    launch_env,
) -> None:
    from hermes_orchestrator.builder_seats import read_managed_channel_identity

    make, *_ = launch_env
    path = _generate(make((NOTION,)))
    assert read_managed_channel_identity(path, session_id=SESSION) == (
        "cell-demo",
        "max-b",
        3,
    )


def test_sole_control_server_ignores_standard_servers_only() -> None:
    control = {"type": "stdio"}
    assert sole_control_server({"notion": {}, CHANNEL_SERVER_NAME: control}) == (
        CHANNEL_SERVER_NAME,
        control,
    )
    # Still refused: no control server, or both spellings at once.
    assert sole_control_server({"notion": {}}) is None
    assert (
        sole_control_server(
            {"notion": {}, CHANNEL_SERVER_NAME: {}, LEGACY_CHANNEL_SERVER_NAME: {}}
        )
        is None
    )


# --- the secret never leaves the Keychain except into the server's env ---


def _fake_security(bin_dir: Path, record: Path, *, present: bool) -> None:
    """A ``security`` stub: records its own argv, prints the sentinel on
    stdout for the one item it holds, or exits 44 (errSecItemNotFound)."""

    store = bin_dir.parent / FAKE_KEYCHAIN_DIR / "item"
    store.parent.mkdir(exist_ok=True)
    store.write_text(SENTINEL + "\n", encoding="utf-8")
    body = (
        f'printf "%s\\n" "$*" >> {record}\n'
        f'if [ "$1" = find-generic-password ] && [ "$4" = {SERVICE} ] '
        f'&& [ "$6" = {ACCOUNT} ]; then cat {store}; exit 0; fi\n'
        "exit 44\n"
    )
    if not present:
        body = f'printf "%s\\n" "$*" >> {record}\nexit 44\n'
    script = bin_dir / "security"
    script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    script.chmod(0o700)


def _fake_server(bin_dir: Path, out: Path) -> Path:
    """A stand-in MCP server: writes its argv and the SHA-256 of the
    token it received (never the token itself) and exits."""

    script = bin_dir / "fake-notion-mcp"
    script.write_text(
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import hashlib, json, os, sys
            token = os.environ.get("NOTION_TOKEN", "")
            with open({str(out)!r}, "w") as f:
                json.dump({{"argv": sys.argv,
                           "sha": hashlib.sha256(token.encode()).hexdigest()}}, f)
            """
        ),
        encoding="utf-8",
    )
    script.chmod(0o700)
    return script


def _run_wrapper(
    tmp_path: Path, entry: dict, fake_bin: Path
) -> subprocess.CompletedProcess:
    """Run the generated entry's wrapper argv exactly as Claude Code
    would, through the real CLI parser -- ``python -c main()`` stands in
    for the stable launcher script (which only execs this CLI)."""

    env = {
        "PATH": f"{fake_bin}:/usr/bin:/bin",
        "HOME": str(tmp_path / "home"),
        "PYTHONPATH": os.pathsep.join(sys.path),
    }
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from hermes_orchestrator.cli import main; "
            "sys.exit(main(sys.argv[1:]))",
            *entry["args"],
        ],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_the_token_reaches_only_the_server_environment(
    launch_env, tmp_path: Path, caplog: pytest.LogCaptureFixture, capsys
) -> None:
    caplog.set_level(logging.DEBUG)
    make, *_ = launch_env
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    record = tmp_path / "security-argv.log"
    out = tmp_path / "server-saw.json"
    _fake_security(fake_bin, record, present=True)
    server_path = _fake_server(fake_bin, out)
    launcher = make(
        (
            StandardMcpServer(
                name="notion",
                command=(str(server_path), "--stdio"),
                keychain_env={"NOTION_TOKEN": {"service": SERVICE, "account": ACCOUNT}},
            ),
        )
    )
    config_path = _generate(launcher)
    entry = json.loads(config_path.read_text(encoding="utf-8"))["mcpServers"]["notion"]

    completed = _run_wrapper(tmp_path, entry, fake_bin)

    assert completed.returncode == 0, completed.stderr
    seen = json.loads(out.read_text(encoding="utf-8"))
    # The server got the token -- in its environment only.
    assert seen["sha"] == hashlib.sha256(SENTINEL.encode()).hexdigest()
    assert seen["argv"] == [str(server_path), "--stdio"]
    assert all(SENTINEL not in token for token in seen["argv"])
    # ``security`` was asked by reference; the value came back on a pipe.
    assert SENTINEL not in record.read_text(encoding="utf-8")
    assert SENTINEL not in " ".join(entry["args"])
    # Nothing written anywhere under the test root carries it: not the
    # config, the capability file, the state db, or any record.
    assert _scan_for_sentinel(tmp_path) == []
    # Nor any captured output or log.
    captured = capsys.readouterr()
    assert SENTINEL not in completed.stdout + completed.stderr
    assert SENTINEL not in captured.out + captured.err + caplog.text


def test_a_missing_keychain_item_fails_only_that_server(
    launch_env, tmp_path: Path
) -> None:
    make, state_dir, sidecar, caps = launch_env
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    record = tmp_path / "security-argv.log"
    out = tmp_path / "server-saw.json"
    _fake_security(fake_bin, record, present=False)
    server_path = _fake_server(fake_bin, out)
    launcher = make(
        (
            StandardMcpServer(
                name="notion",
                command=(str(server_path),),
                keychain_env={"NOTION_TOKEN": {"service": SERVICE, "account": ACCOUNT}},
            ),
        )
    )

    # The launch itself reads no Keychain item, so it succeeds and
    # harness-control is intact.
    config_path = _generate(launcher)
    document = json.loads(config_path.read_text(encoding="utf-8"))
    assert _control_proof(document, state_dir, sidecar, caps) is None

    completed = _run_wrapper(tmp_path, document["mcpServers"]["notion"], fake_bin)

    assert completed.returncode == KEYCHAIN_EXEC_UNAVAILABLE_EXIT
    assert not out.exists()  # the server was never started
    assert completed.stdout == ""  # nothing on the MCP stdio channel
    line = completed.stderr.strip().splitlines()[-1]
    assert line == (
        f"harness mcp notion: keychain item service={SERVICE} "
        f"account={ACCOUNT} for NOTION_TOKEN is missing; server not started"
    )


class _FakeKeychain:
    def __init__(self, value: str | None) -> None:
        self.value = value
        self.calls: list[tuple[str, str]] = []

    def read_classified(self, service: str, account: str) -> str:
        self.calls.append((service, account))
        if self.value is None:
            raise KeychainItemMissing("keychain item not found")
        return self.value


def test_keychain_exec_puts_the_secret_in_env_not_argv() -> None:
    execs: list[tuple[str, list[str], dict[str, str]]] = []
    err = io.StringIO()
    code = keychain_exec(
        server="notion",
        secret_specs=[f"NOTION_TOKEN={SERVICE}:{ACCOUNT}"],
        command=["--", "npx", "-y", "@notionhq/notion-mcp-server"],
        keychain=_FakeKeychain(SENTINEL),
        environ={"PATH": "/usr/bin"},
        execvpe=lambda file, argv, env: execs.append((file, list(argv), dict(env))),
        stderr=err,
    )
    assert code == 0
    [(file, argv, env)] = execs
    assert file == "npx"
    assert argv == ["npx", "-y", "@notionhq/notion-mcp-server"]
    assert env == {"PATH": "/usr/bin", "NOTION_TOKEN": SENTINEL}
    assert err.getvalue() == ""


def test_an_exec_failure_never_echoes_the_environment() -> None:
    def boom(file, argv, env):
        raise FileNotFoundError(2, f"No such file {env}")

    err = io.StringIO()
    code = keychain_exec(
        server="notion",
        secret_specs=[f"NOTION_TOKEN={SERVICE}:{ACCOUNT}"],
        command=["--", "/nope/npx"],
        keychain=_FakeKeychain(SENTINEL),
        environ={},
        execvpe=boom,
        stderr=err,
    )
    assert code == KEYCHAIN_EXEC_UNAVAILABLE_EXIT
    assert SENTINEL not in err.getvalue()
    assert "cannot exec '/nope/npx' (FileNotFoundError)" in err.getvalue()


@pytest.mark.parametrize(
    "spec", ["NOTION_TOKEN", "lower=s:a", "X=s a:b", "X=s:a:b", "X=s:"]
)
def test_malformed_secret_specs_refuse_before_any_read(spec: str) -> None:
    keychain = _FakeKeychain(SENTINEL)
    err = io.StringIO()
    code = keychain_exec(
        server="notion",
        secret_specs=[spec],
        command=["npx"],
        keychain=keychain,
        execvpe=lambda *_: pytest.fail("must not exec"),
        stderr=err,
    )
    assert code == 2
    assert keychain.calls == []


# --- config ---


def _write_config(root: Path, body: str) -> Path:
    config_dir = root / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config_dir / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    (config_dir / "mcp.yaml").write_text(textwrap.dedent(body), encoding="utf-8")
    return config_dir


def test_settings_load_the_standard_list(tmp_path: Path) -> None:
    _write_config(
        tmp_path,
        f"""\
        standard_mcp_servers:
          - name: notion
            command: [/opt/homebrew/bin/npx, -y, "@notionhq/notion-mcp-server@2.5.2"]
            keychain_env:
              NOTION_TOKEN: {{service: {SERVICE}, account: {ACCOUNT}}}
        """,
    )
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.standard_mcp_servers == (NOTION,)


def test_no_config_file_means_no_standard_servers(tmp_path: Path) -> None:
    assert load_standard_mcp_servers(tmp_path / "config") == ()


@pytest.mark.parametrize(
    "server",
    [
        # An inline value would be written into every session's config.
        {"name": "notion", "command": ["npx"], "env": {"NOTION_TOKEN": "x"}},
        {"name": CHANNEL_SERVER_NAME, "command": ["npx"]},
        {"name": LEGACY_CHANNEL_SERVER_NAME, "command": ["npx"]},
        {"name": "Notion", "command": ["npx"]},
        {"name": "notion", "command": []},
        {
            "name": "notion",
            "command": ["npx"],
            "keychain_env": {"notion_token": {"service": "s", "account": "a"}},
        },
        {
            "name": "notion",
            "command": ["npx"],
            "keychain_env": {"T": {"service": "has space", "account": "a"}},
        },
    ],
)
def test_invalid_standard_servers_refuse(server: dict) -> None:
    with pytest.raises(ValidationError):
        StandardMcpConfig.model_validate({"standard_mcp_servers": [server]})


def test_duplicate_names_refuse() -> None:
    with pytest.raises(ValidationError):
        StandardMcpConfig.model_validate(
            {
                "standard_mcp_servers": [
                    {"name": "notion", "command": ["a"]},
                    {"name": "notion", "command": ["b"]},
                ]
            }
        )


def test_the_shipped_example_is_the_documented_notion_entry() -> None:
    import yaml

    example = Path(__file__).resolve().parents[1] / "config" / "mcp.example.yaml"
    document = yaml.safe_load(example.read_text(encoding="utf-8"))
    [server] = StandardMcpConfig.model_validate(document).standard_mcp_servers
    assert server == NOTION


def test_the_example_pins_the_notion_server_version() -> None:
    package = NOTION.command[-1]
    assert package.startswith("@notionhq/notion-mcp-server@")
    version = package.rsplit("@", 1)[1]
    assert all(part.isdigit() for part in version.split(".")), version


# --- an invalid mcp.yaml never takes the harness down ---


@pytest.mark.parametrize(
    "body",
    [
        # A token pasted inline by mistake: refused, and never echoed.
        f"""\
        standard_mcp_servers:
          - name: notion
            command: [npx]
            env: {{NOTION_TOKEN: {SENTINEL}}}
        """,
        f"standard_mcp_servers: [{{name: notion, command: [npx], x: '{SENTINEL}\n",
        "- just a list\n",
    ],
)
def test_an_invalid_mcp_yaml_leaves_settings_loadable_with_a_visible_error(
    tmp_path: Path, body: str
) -> None:
    _write_config(tmp_path, body)
    settings = load_settings(tmp_path, tmp_path / "state")
    assert settings.standard_mcp_servers == ()
    assert settings.standard_mcp_error is not None
    assert "mcp.yaml" in settings.standard_mcp_error
    assert SENTINEL not in settings.standard_mcp_error


def test_a_valid_or_absent_mcp_yaml_has_no_error(tmp_path: Path) -> None:
    config_dir = _write_config(tmp_path, "standard_mcp_servers: []\n")
    assert load_settings(tmp_path, tmp_path / "state").standard_mcp_error is None
    (config_dir / "mcp.yaml").unlink()
    assert load_settings(tmp_path, tmp_path / "state").standard_mcp_error is None


def test_roles_status_surfaces_the_standard_mcp_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from hermes_orchestrator.cli import main

    _write_config(tmp_path, "standard_mcp_servers: [{name: notion}]\n")
    base = ["--repo-root", str(tmp_path), "--state-dir", str(tmp_path / "state")]
    assert main([*base, "init", "--json"]) == 0
    capsys.readouterr()
    assert main([*base, "roles", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert "standard_mcp_servers.0.command" in payload["standard_mcp_error"]
    assert main([*base, "roles", "status"]) == 0
    assert "standard MCP config invalid" in capsys.readouterr().out


# --- the secret env/service allowlist, at load and at exec ---

_REFUSED_REFS = [
    ("PATH", SERVICE),
    ("NODE_OPTIONS", SERVICE),
    ("LD_PRELOAD", SERVICE),
    ("DYLD_INSERT_LIBRARIES", SERVICE),
    ("PYTHONPATH", SERVICE),
    ("PYTHONSTARTUP", SERVICE),
    ("NOTION_TOKEN", "hermes-orchestrator-cmux"),
    ("NOTION_TOKEN", "harness-mcp-"),
]


@pytest.mark.parametrize(("env_name", "service"), _REFUSED_REFS)
def test_unsafe_secret_refs_refuse_at_config_load(env_name: str, service: str) -> None:
    with pytest.raises(ValidationError):
        StandardMcpServer(
            name="notion",
            command=("npx",),
            keychain_env={env_name: {"service": service, "account": ACCOUNT}},
        )


@pytest.mark.parametrize(("env_name", "service"), _REFUSED_REFS)
def test_unsafe_secret_refs_refuse_in_keychain_exec(
    env_name: str, service: str
) -> None:
    keychain = _FakeKeychain(SENTINEL)
    err = io.StringIO()
    code = keychain_exec(
        server="notion",
        secret_specs=[f"{env_name}={service}:{ACCOUNT}"],
        command=["npx"],
        keychain=keychain,
        execvpe=lambda *_: pytest.fail("must not exec"),
        stderr=err,
    )
    assert code == 2
    assert keychain.calls == []
    assert "refused --secret-env" in err.getvalue()
