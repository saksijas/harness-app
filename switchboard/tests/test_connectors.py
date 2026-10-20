"""Connectors Task 2: the config validators and the leaf rules
(`runtimes/connectors.py`), in isolation.

How they could fail (written before the code):
- a name that is empty, too long, carries a path or control character, or
  a list with more than 20 entries or a duplicate, is accepted and later
  matched against a tool id nobody meant;
- a name with `__` (the MCP id separator) or odd spacing is mapped to a
  server id the Claude CLI never uses, so the allowlisted connector is
  denied, or worse, matches another connector;
- case: `linear` configured does not match the CLI's `claude_ai_Linear`;
- `read_tools` with a pattern that matches every tool (`*`, `?*`, `**`)
  turns every write into a read;
- `is_read` matches case-insensitively or on the whole tool id, so a write
  named `Get_...` or a server named `list_x` reads as a read;
- `connector_of` accepts a tool id with no tool part, a foreign prefix, or
  a connector that is not on the allowlist;
- the approval timeout reaches the orchestrator's wake timeout, so a wake is
  cut off while the approval still waits;
- hosts accept a wildcard or an IP (the one host validator is skipped).
"""

import pytest
from pydantic import ValidationError

from switchboard.config import ConnectorsSettings, RepoConfig
from switchboard.orchestrator.agent import WAKE_TIMEOUT_SECONDS
from switchboard.runtimes import connectors as c


def settings(**kw):
    return ConnectorsSettings.model_validate(kw)


# --- config -------------------------------------------------------------------


def test_defaults_are_off():
    s = ConnectorsSettings()
    assert s.claude == [] and s.codex == []
    assert not s.on("claude") and not s.on("codex") and not s.any()
    assert s.read_tools == list(c.DEFAULT_READ_TOOLS)
    assert s.hosts.claude == ["mcp-proxy.anthropic.com"]
    assert s.hosts.codex == ["chatgpt.com"]
    assert RepoConfig(alias="a", path="/tmp/a").connectors is False


@pytest.mark.parametrize(
    "name",
    ["", " ", "a/b", "x\ny", "../etc", "a:b", "n" * 65, "Lin\tear", "é"],
)
def test_bad_names_are_config_errors(name):
    with pytest.raises(ValidationError):
        settings(claude=[name])
    with pytest.raises(ValidationError):
        settings(codex=[name])


def test_name_limits():
    ok = settings(claude=["Linear", "Notion 2", "my-app.v2", "a_b"])
    assert ok.claude == ["Linear", "Notion 2", "my-app.v2", "a_b"]
    with pytest.raises(ValidationError, match="at most 20"):
        settings(claude=[f"c{i}" for i in range(21)])
    with pytest.raises(ValidationError, match="duplicate"):
        settings(claude=["Linear", "linear"])


@pytest.mark.parametrize("pattern", ["*", "**", "?*", "*?", "*?*", "[!@]*"])
def test_a_read_glob_that_matches_everything_is_refused(pattern):
    with pytest.raises(ValidationError, match="matches every tool"):
        settings(read_tools=[pattern])


@pytest.mark.parametrize("pattern", ["", " ", "x" * 101])
def test_bad_read_globs(pattern):
    with pytest.raises(ValidationError):
        settings(read_tools=[pattern])


def test_timeout_bounds():
    assert settings(approval_timeout_seconds=30).approval_timeout_seconds == 30
    top = int(WAKE_TIMEOUT_SECONDS) - 120
    assert settings(approval_timeout_seconds=top).approval_timeout_seconds == top
    for bad in (29, top + 1, 0, -5):
        with pytest.raises(ValidationError):
            settings(approval_timeout_seconds=bad)


def test_hosts_use_the_one_validator():
    for bad in (["*.anthropic.com"], ["127.0.0.1"], ["https://x.example"]):
        with pytest.raises(ValidationError):
            settings(hosts={"claude": bad})
    got = settings(hosts={"claude": ["MCP.Example.com"]})
    assert got.hosts.claude == ["mcp.example.com"]
    assert got.hosts.codex == ["chatgpt.com"]  # a runtime left out keeps it
    with pytest.raises(ValidationError):
        settings(hosts={"gemini": ["x.example.com"]})


def test_unknown_keys_are_refused():
    with pytest.raises(ValidationError):
        settings(claud=["Linear"])


# --- the leaf rules ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "server"),
    [
        ("Linear", "claude_ai_Linear"),
        ("Google Drive", "claude_ai_Google_Drive"),
        ("Linear__Beta", "claude_ai_Linear_Beta"),
        (" Notion ", "claude_ai_Notion"),
        ("my-app.v2", "claude_ai_my-app_v2"),
    ],
)
def test_claude_server_follows_the_cli(name, server):
    assert c.claude_server(name) == server


def test_connector_of_claude():
    allowed = ("Linear", "Linear__Beta")
    assert c.connector_of("mcp__claude_ai_Linear__list_issues", "claude", allowed) == (
        "Linear"
    )
    assert c.connector_of("mcp__claude_ai_linear__list_issues", "claude", allowed) == (
        "Linear"
    )
    assert c.connector_of("mcp__claude_ai_Linear_Beta__x", "claude", allowed) == (
        "Linear__Beta"
    )
    for tool in (
        "mcp__claude_ai_Gmail__send",
        "mcp__claude_ai_Linear",
        "mcp__claude_ai_Linear__",
        "mcp__switchboard__status",
        "mcp__codex_apps__linear__x",
        "Bash",
        "",
        "claude_ai_Linear__x",
    ):
        assert c.connector_of(tool, "claude", allowed) is None, tool
    assert c.connector_of("mcp__claude_ai_Linear__x", "claude", ()) is None
    assert c.connector_of("mcp__claude_ai___x", "claude", ("",)) is None


def test_connector_of_codex():
    allowed = ("linear",)
    tool = c.codex_tool_id("linear", "create_issue")
    assert tool == "mcp__codex_apps__linear__create_issue"
    assert c.connector_of(tool, "codex", allowed) == "linear"
    assert c.connector_of(c.codex_tool_id("Linear", "x"), "codex", allowed) == "linear"
    assert c.connector_of(c.codex_tool_id("gmail", "x"), "codex", allowed) is None
    assert c.connector_of("mcp__claude_ai_linear__x", "codex", allowed) is None
    assert c.bare_tool(tool) == "create_issue"
    assert c.bare_tool("mcp__claude_ai_Linear__list_issues") == "list_issues"


def test_is_read():
    reads = c.DEFAULT_READ_TOOLS
    for name in ("get_issue", "list_issues", "search", "searchPages", "fetch_doc",
                 "query_database"):  # fmt: skip
        assert c.is_read(name, reads), name
    for name in ("create_issue", "Get_issue", "update_page", "delete", "",
                 "post_list_issue", "x_get_y"):  # fmt: skip
        assert not c.is_read(name, reads), name
    assert not c.is_read("get_issue", ())


def test_classify():
    allowed, reads = ("Linear",), c.DEFAULT_READ_TOOLS
    assert c.classify("mcp__claude_ai_Linear__list_issues", "claude", allowed,
                      reads) == ("read", "Linear")  # fmt: skip
    assert c.classify("mcp__claude_ai_Linear__create_issue", "claude", allowed,
                      reads) == ("write", "Linear")  # fmt: skip
    assert c.classify("mcp__claude_ai_Gmail__list", "claude", allowed, reads) is None
    assert c.is_connector_tool("mcp__claude_ai_Gmail__send")
    assert c.is_connector_tool(c.codex_tool_id("gmail", "send"))
    assert not c.is_connector_tool("mcp__switchboard_worker__ask_orchestrator")
    assert not c.is_connector_tool("mcp__db__query")


def test_matches_everything():
    for p in ("*", "**", "?*", "*?*", "[!@]*"):
        assert c.matches_everything(p), p
    for p in ("get_*", "list_*", "search*", "?", "??", "x*"):
        assert not c.matches_everything(p), p


def test_write_probe_avoids_reads():
    assert not c.is_read(c.write_probe(c.DEFAULT_READ_TOOLS), c.DEFAULT_READ_TOOLS)
    assert not c.is_read(c.write_probe(("create_*",)), ("create_*",))
