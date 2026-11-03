"""049 Task 2: drafting an install from the orchestrator's tool input.

Failure modes, written before the code:
1. a secret pasted in a snippet is stored or echoed (Review Focus 1);
2. a launcher (`npx`, `uvx`) is pinned as is, or refused instead of drafted
   as a package;
3. a relative command, docker or `sh -c` is drafted;
4. text that does not come from the operator's message starts an install;
5. a reserved or connector name, plain http to a remote host, or a URL with
   a credential is drafted.
"""

import pytest

from switchboard.core import mcp_install_draft as md
from switchboard.core.mcp_installs import SCOPE_ORCHESTRATOR


def mk(message="install the sentry mcp", **args):
    args.setdefault("name", "sentry")
    return md.draft(args, message_text=message, connectors=["Linear"])


def test_url_draft():
    d = mk(url="https://mcp.sentry.dev/mcp", header_keys=["Authorization"])
    assert d.scope == SCOPE_ORCHESTRATOR and d.package is None
    assert d.definition["transport"] == "http"
    assert d.definition["url"] == "https://mcp.sentry.dev/mcp"
    assert d.definition["header_keys"] == ["Authorization"]
    sse = mk(url="https://mcp.sentry.dev/sse", transport="sse")
    assert sse.definition["transport"] == "sse"
    # the host names the server even when the name does not
    d = mk(
        message="add mcp.sentry.dev please", name="errs", url="https://mcp.sentry.dev"
    )
    assert d.name == "errs"


def test_scope_forms():
    assert (
        mk(url="https://x.sentry.dev", scope={"kind": "jam", "repo": "app"}).scope
        == "@jam:app"
    )
    assert (
        mk(url="https://x.sentry.dev", scope={"kind": "builders", "repo": "app"}).scope
        == "@builders:app"
    )
    with pytest.raises(md.InstallError):
        mk(url="https://x.sentry.dev", scope={"kind": "jam"})


def test_command_absolute_required(tmp_path):
    with pytest.raises(md.DraftError, match="absolute path"):
        mk(command="sentry-mcp")
    binary = tmp_path / "bin" / "sentry-mcp"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    d = md.draft(
        {
            "name": "sentry",
            "command": str(binary),
            "args": ["--stdio"],
            "env_keys": ["TOKEN"],
        },
        message_text="sentry please",
        roots=(tmp_path / "wt",),
    )
    assert d.definition["command"] == str(binary)
    assert d.definition["args"] == ["--stdio"] and d.definition["env_keys"] == ["TOKEN"]
    with pytest.raises(md.DraftError, match="agent-writable"):
        md.draft(
            {"name": "sentry", "command": str(binary)},
            message_text="sentry",
            roots=(tmp_path,),
        )


def test_npx_becomes_npm_package():
    d = mk(
        command="npx",
        args=["-y", "@sentry/mcp-server@1.2.3", "--stdio"],
        env_keys=["SENTRY_TOKEN"],
    )
    assert d.package == {
        "manager": "npm",
        "package": "@sentry/mcp-server",
        "version": "1.2.3",
        "args": ["--stdio"],
    }
    assert d.definition["command"] is None and d.definition["args"] == ["--stdio"]
    assert d.definition["env_keys"] == ["SENTRY_TOKEN"]
    # one string, no version: resolved later
    d = mk(command="npx -y @sentry/mcp-server")
    assert d.package["version"] is None
    with pytest.raises(md.DraftError, match="exact version"):
        mk(command="npx", args=["@sentry/mcp-server@^1"])


def test_uvx_becomes_pypi_package():
    d = mk(
        message="install mcp-server-sentry",
        name="sentry",
        command="uvx",
        args=["mcp-server-sentry==0.4.0"],
    )
    assert d.package == {
        "manager": "pypi",
        "package": "mcp-server-sentry",
        "version": "0.4.0",
        "entry": "mcp-server-sentry",
        "args": [],
    }
    d = mk(command="uvx", args=["--from", "sentry-tools==2.0", "sentry-mcp", "-v"])
    assert (d.package["package"], d.package["version"], d.package["entry"]) == (
        "sentry-tools",
        "2.0",
        "sentry-mcp",
    )
    assert d.package["args"] == ["-v"]
    d = mk(command="/usr/local/bin/uv", args=["tool", "run", "sentry-mcp"])
    assert d.package["entry"] == "sentry-mcp"
    assert mk(package="pypi:sentry-mcp==1.0").package["version"] == "1.0"
    assert mk(package="npm:sentry-mcp").package["manager"] == "npm"


def test_docker_refused():
    for cmd, args in (
        ("/usr/local/bin/docker", ["run", "sentry"]),
        ("/bin/sh", ["-c", "npx -y sentry"]),
        ("bunx", ["sentry"]),
    ):
        with pytest.raises(md.DraftError):
            mk(command=cmd, args=args)


def test_snippet_values_dropped():
    snippet = {
        "mcpServers": {
            "whatever": {
                "command": "npx",
                "args": ["-y", "sentry-mcp@1.0.0"],
                "env": {"TOKEN": "sk-live-123"},
            }
        }
    }
    d = mk(snippet=snippet)
    assert d.definition["env_keys"] == ["TOKEN"]
    assert d.dropped_values is True
    assert "sk-live-123" not in repr(d)
    url = {
        "sentry": {
            "type": "http",
            "url": "https://mcp.sentry.dev/mcp",
            "headers": {"Authorization": "Bearer sk-live-456"},
        }
    }
    d = mk(snippet=url)
    assert d.definition["header_keys"] == ["Authorization"] and d.dropped_values
    assert "sk-live-456" not in repr(d)
    # as JSON text, and an error never echoes a value
    with pytest.raises(md.DraftError) as err:
        mk(
            snippet='{"a": {"command": "npx", "args": ["x"],'
            ' "env": {"T": "sk-live-789"}}, "b": {}}'
        )
    assert "sk-live-789" not in str(err.value)
    assert (
        mk(
            snippet={"s": {"type": "http", "url": "https://mcp.sentry.dev"}}
        ).dropped_values
        is False
    )


def test_message_must_name_server():
    with pytest.raises(md.DraftError, match="does not name this server"):
        mk(message="please help with the build", url="https://mcp.other.dev")
    with pytest.raises(md.DraftError, match="does not name this server"):
        mk(message="hello", name="zz", package="npm:@acme/thing")
    assert (
        mk(message="add @acme/thing", name="zz", package="npm:@acme/thing").name == "zz"
    )
    assert mk(message="add THING", name="zz", package="npm:@acme/thing").name == "zz"


def test_reserved_and_connector_names_refused():
    for name in ("switchboard", "switchboard_worker", "linear", "claude_ai_linear"):
        with pytest.raises(md.InstallError):
            mk(message=f"install {name}", name=name, url="https://x.example.com")


def test_plain_http_refused():
    with pytest.raises(md.DraftError, match="https"):
        mk(url="http://mcp.sentry.dev")
    assert mk(
        url="http://localhost:3000/mcp", message="sentry on localhost"
    ).definition["url"]
    with pytest.raises(md.DraftError, match="user or password"):
        mk(url="https://u:p@mcp.sentry.dev")
    with pytest.raises(md.DraftError, match="credential"):
        mk(url="https://mcp.sentry.dev/?api_key=abc")


def test_credentials_in_args_refused():
    with pytest.raises(md.DraftError, match="credential") as err:
        mk(command="npx", args=["-y", "sentry-mcp", "--access-token", "sk-live-1"])
    assert "sk-live-1" not in str(err.value)
    with pytest.raises(md.DraftError, match="credential"):
        mk(command="npx", args=["-y", "sentry-mcp", "--api-key=sk-live-1"])


def test_exactly_one_form_and_key_rules():
    with pytest.raises(md.DraftError, match="exactly one"):
        mk()
    with pytest.raises(md.DraftError, match="exactly one"):
        mk(url="https://mcp.sentry.dev", package="npm:sentry")
    with pytest.raises(md.DraftError, match="header keys"):
        mk(url="https://mcp.sentry.dev", env_keys=["TOKEN"])
    with pytest.raises(md.DraftError, match="load code"):
        mk(package="npm:sentry-mcp", env_keys=["NODE_OPTIONS"])
    with pytest.raises(md.DraftError, match="not a key name"):
        mk(package="npm:sentry-mcp", env_keys=["A B"])
