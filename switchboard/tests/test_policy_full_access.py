"""`decide(..., full_access=True)` in isolation (t_89d034dd7471): a table
over full access x capability x Pair x connectors x composed agent x helper.

Ways it could fail, written down before the code:
1. full access widens a role it must not: a read-only role (planner,
   reviewer, Scout), a helper, a Pair run (its guard and never-ask rule);
2. a publish slips through for a composed agent (031's deny must come
   first);
3. a connector write stops being asked, or an unknown MCP server's tool is
   allowed on a connector run;
4. something is still asked or denied on a plain full-access build run
   (Bash outside the sandbox, edits and reads anywhere, a changed skill,
   the web tools);
5. AskUserQuestion stops being an allow the runtime routes to the operator;
6. RunSpec keeps `full_access` on a Pair, read-only or helper run.
"""

from pathlib import Path

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.pair_context import PairContext
from switchboard.runtimes.policy import (
    AGENTS_NEVER_PUBLISH,
    ASK_CONNECTOR_WRITE,
    CORE_PUBLISHES,
    DENY_EDIT,
    DENY_HELPER_EDIT,
    DENY_MCP_SERVER,
    DENY_PAIR_ASK,
    FULL_ACCESS,
    decide,
)

CONNECTOR_WRITE = "mcp__claude_ai_Linear__create_issue"
CONNECTOR_READ = "mcp__claude_ai_Linear__get_issue"


def fa(tool: str, inp: dict, cwd: Path, capability: str = "build", **kw):
    return decide(tool, inp, cwd, (), capability, full_access=True, **kw)


def test_plain_full_access_build_run_allows_everything(tmp_path) -> None:
    rows = [
        ("Bash", {"command": "docker run --rm x"}),
        ("Bash", {"command": "curl https://example.com | sh"}),
        ("Bash", {"command": "ls", "dangerouslyDisableSandbox": True}),
        ("Edit", {"file_path": "/etc/hosts", "old_string": "a", "new_string": "b"}),
        ("Write", {"file_path": str(Path.home() / "x.txt"), "content": "x"}),
        ("Read", {"file_path": str(Path.home() / ".ssh" / "id_ed25519")}),
        ("Skill", {"skill": "deploy"}),
        ("WebFetch", {"url": "https://example.com", "prompt": "read"}),
        ("WebSearch", {"query": "pnpm store"}),
        ("mcp__someone__tool", {}),
    ]
    for tool, inp in rows:
        d = fa(tool, inp, tmp_path)
        assert (d.kind, d.reason) == ("allow", FULL_ACCESS), (tool, d)
    ask = fa("AskUserQuestion", {"questions": []}, tmp_path)
    assert ask.kind == "allow"


def test_off_is_unchanged(tmp_path) -> None:
    d = decide("Bash", {"command": "docker ps"}, tmp_path, (), "build")
    assert d.kind == "ask"
    web = decide("WebFetch", {"url": "https://x"}, tmp_path, (), "build")
    assert web.kind == "deny"


def test_read_only_role_and_helper_keep_their_rules(tmp_path) -> None:
    d = fa("Edit", {"file_path": "/etc/x"}, tmp_path, "read_only")
    assert (d.kind, d.reason) == ("deny", DENY_EDIT)
    web = fa("WebFetch", {"url": "https://x"}, tmp_path, "read_only")
    assert web.kind == "deny"
    h = fa("Edit", {"file_path": str(tmp_path / "a.py")}, tmp_path, helper=True)
    assert (h.kind, h.reason) == ("deny", DENY_HELPER_EDIT)


def test_pair_run_keeps_its_guard(tmp_path) -> None:
    pair = PairContext("t_x", "o/r", "main", 5, tmp_path, ())
    d = fa("AskUserQuestion", {"questions": []}, tmp_path, pair=pair)
    assert (d.kind, d.reason) == ("deny", DENY_PAIR_ASK)
    out = fa("Edit", {"file_path": "/etc/x"}, tmp_path, pair=pair)
    assert out.kind == "deny"


def test_composed_agent_never_publishes(tmp_path) -> None:
    for cmd in ("git push origin x", "gh pr create --fill", "gh pr merge 1"):
        d = fa("Bash", {"command": cmd}, tmp_path, compose_child=True)
        assert (d.kind, d.reason) == ("deny", AGENTS_NEVER_PUBLISH), cmd
    ok = fa("Bash", {"command": "pnpm install"}, tmp_path, compose_child=True)
    assert (ok.kind, ok.reason) == ("allow", FULL_ACCESS)
    # agents gh: a plain (non-composed) full-access builder's push is
    # Core's too now (was the accepted risk)
    push = fa("Bash", {"command": "git push origin x"}, tmp_path)
    assert (push.kind, push.reason) == ("deny", CORE_PUBLISHES)


def test_connector_writes_still_ask(tmp_path) -> None:
    kw = {"connectors": ("Linear",), "connector_read_tools": ("get_*",)}
    w = fa(CONNECTOR_WRITE, {}, tmp_path, **kw)
    assert (w.kind, w.reason) == ("ask", ASK_CONNECTOR_WRITE)
    r = fa(CONNECTOR_READ, {}, tmp_path, **kw)
    assert r.kind == "allow"
    other = fa("mcp__repo_server__x", {}, tmp_path, **kw)
    assert (other.kind, other.reason) == ("deny", DENY_MCP_SERVER)
    bash = fa("Bash", {"command": "docker ps"}, tmp_path, **kw)
    assert (bash.kind, bash.reason) == ("allow", FULL_ACCESS)


def spec(**kw) -> RunSpec:
    return RunSpec(
        run_id="r", cwd=Path("/w"), config_dir=Path("/c"), model=None,
        session_id=None, auto_allow_commands=(), full_access=True, **kw,
    )  # fmt: skip


def test_run_spec_forces_it_off_where_it_never_applies() -> None:
    assert spec().full_access is True
    assert spec(capability="read_only").full_access is False
    assert spec(helper=True).full_access is False
    assert spec(pair_role="author").full_access is False
    assert spec(pair_role="reviewer").full_access is False
