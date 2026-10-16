"""The orchestrator's permission boundary.

Failure modes pinned here:
1. A Read/Glob/Grep without a path, or with a relative path, resolves against
   the orchestrator's cwd rather than a configured repo.
2. `..`, symlinks, `~`, absolute glob patterns, or .git/.claude paths (in any
   letter case: APFS is case-insensitive) escape a repo or reach its metadata.
3. A non-string path or pattern (number, list, dict) slips past containment.
4. Shell, write, notebook, web and agent tools (Bash, Edit, Write,
   NotebookEdit, WebFetch, WebSearch, Task) or any unknown tool is allowed.
5. Another MCP server's tool, or a switchboard-prefixed name that is not one of
   the closed tool list (e.g. an answering tool), is allowed.
6. Only the first configured repo is reachable, or a path inside one repo is
   judged against another.
"""

from pathlib import Path

import pytest

from switchboard.orchestrator.policy import (
    MCP_PREFIX,
    READ_ONLY_TOOLS,
    SERVER_NAME,
    orchestrator_allows,
)


def setup_dirs(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "a.py").write_text("x = 1\n")
    (repo / ".git").mkdir()
    (repo / ".claude").mkdir()
    state = tmp_path / "state"
    state.mkdir()
    (state / "sb.db").write_text("")
    (repo / "link").symlink_to(state)
    return repo, state


def test_constants() -> None:
    assert SERVER_NAME == "switchboard"
    assert MCP_PREFIX == "mcp__switchboard__"
    assert READ_ONLY_TOOLS == ("Read", "Glob", "Grep")


def test_allows_switchboard_tools_and_reads_inside_repos(tmp_path) -> None:
    repo, _ = setup_dirs(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    (other / "b.py").write_text("")

    def allow(name: str, tool_input: dict) -> bool:
        return orchestrator_allows(name, tool_input, [repo, other])

    assert allow("mcp__switchboard__status", {})
    assert allow("mcp__switchboard__reply_to_user", {"text": "hi"})
    assert allow("Read", {"file_path": str(repo / "src" / "a.py")})
    assert allow("Read", {"file_path": str(other / "b.py")})  # second repo
    assert allow("Grep", {"pattern": "def ..*", "path": str(repo)})
    assert allow("Grep", {"pattern": "x", "path": str(repo), "glob": "*.py"})
    assert allow("Glob", {"pattern": "src/**/*.py", "path": str(repo / "src")})


def test_denies_escapes_and_metadata(tmp_path) -> None:
    repo, state = setup_dirs(tmp_path)

    def allow(name: str, tool_input: dict) -> bool:
        return orchestrator_allows(name, tool_input, [repo])

    assert not allow("Read", {"file_path": str(state / "sb.db")})
    assert not allow("Read", {"file_path": "src/a.py"})  # relative
    assert not allow("Read", {})  # no path
    assert not allow("Read", {"file_path": "~/secrets"})
    assert not allow("Read", {"file_path": str(repo / "src") + "\0x"})  # NUL
    assert not allow("Read", "not a dict")  # type: ignore[arg-type]
    assert not allow("Read", {"file_path": str(repo / ".git" / "config")})
    assert not allow("Read", {"file_path": str(repo / ".GIT" / "config")})
    assert not allow("Read", {"file_path": str(repo / ".Claude" / "settings.json")})
    assert not allow("Read", {"file_path": str(repo / "src" / ".." / ".." / "state")})
    assert not allow("Read", {"file_path": str(repo / "link" / "sb.db")})
    assert not allow("Grep", {"pattern": "x"})  # no path
    assert not allow("Glob", {"pattern": "*.py"})  # no path
    assert not allow("Grep", {"pattern": "x", "path": str(repo), "glob": "../../*"})
    assert not allow("Grep", {"pattern": "x", "path": str(repo), "glob": ".Git/**"})
    assert not allow("Glob", {"pattern": "/etc/*", "path": str(repo)})
    assert not allow("Glob", {"pattern": "../state/*", "path": str(repo)})
    assert not allow("Glob", {"pattern": "~/*", "path": str(repo)})
    assert not allow("Glob", {"pattern": ".claude/*", "path": str(repo)})
    assert not allow("Glob", {"pattern": "*", "path": str(repo / ".git")})


@pytest.mark.parametrize("bad", [7, None, ["/x"], {"p": 1}, 3.5, True])
def test_denies_non_string_paths_and_patterns(tmp_path, bad) -> None:
    repo, _ = setup_dirs(tmp_path)
    assert not orchestrator_allows("Read", {"file_path": bad}, [repo])
    assert not orchestrator_allows("Grep", {"pattern": "x", "path": bad}, [repo])
    if bad is not None:  # an absent glob filter is fine
        assert not orchestrator_allows(
            "Grep", {"pattern": "x", "path": str(repo), "glob": bad}, [repo]
        )
        assert not orchestrator_allows(
            "Glob", {"pattern": bad, "path": str(repo)}, [repo]
        )


@pytest.mark.parametrize(
    "name",
    [
        "Bash", "Edit", "MultiEdit", "Write", "NotebookEdit", "WebFetch",
        "WebSearch", "Task", "Agent", "LS", "TodoWrite", "KillShell", "Unknown",
        # M4 Task 16: answer_question is now a tool (routine questions only);
        # any other answering name stays denied.
        "", "mcp__other__read", "mcp__switchboard__answer_permission",
        "mcp__switchboard__", "mcp__switchboard__status_x",
    ],
)  # fmt: skip
def test_denies_every_other_tool(tmp_path, name) -> None:
    repo, _ = setup_dirs(tmp_path)
    tool_input = {"command": "ls", "file_path": str(repo / "src" / "a.py")}
    tool_input |= {"path": str(repo), "url": "https://example.com", "prompt": "x"}
    assert not orchestrator_allows(name, tool_input, [repo])


def test_no_repos_means_no_reads(tmp_path) -> None:
    repo, _ = setup_dirs(tmp_path)
    assert not orchestrator_allows("Read", {"file_path": str(repo / "src")}, [])
    assert orchestrator_allows("mcp__switchboard__status", {}, [])


def test_uses_the_public_m1_containment_helpers() -> None:
    from switchboard.orchestrator import policy
    from switchboard.runtimes.policy import is_path_inside, is_pattern_ok

    assert policy.is_path_inside is is_path_inside
    assert policy.is_pattern_ok is is_pattern_ok


# attachments Task 3
def test_read_roots_allow_read_only_inside_them(tmp_path) -> None:
    """7. A read root (the chat's attachments) lets Read, and only Read, open
    an absolute path inside it; `..`, a symlink out, a relative path and the
    metadata dirs stay refused."""
    repo, state = setup_dirs(tmp_path)
    root = tmp_path / "worktrees" / "_attachments"
    (root / "a_1").mkdir(parents=True)
    (root / "a_1" / "shot.png").write_bytes(b"\x89PNG")
    (root / "a_1" / "out").symlink_to(state)
    shot = str(root / "a_1" / "shot.png")

    def allow(name: str, tool_input: dict) -> bool:
        return orchestrator_allows(name, tool_input, [repo], read_roots=[root])

    assert allow("Read", {"file_path": shot})
    assert allow("Read", {"file_path": str(repo / "src" / "a.py")})  # repos too
    assert not orchestrator_allows("Read", {"file_path": shot}, [repo])  # no root
    assert not allow("Read", {"file_path": f"{root}/../_orchestrator/x"})
    assert not allow("Read", {"file_path": str(root / "a_1" / "out" / "sb.db")})
    assert not allow("Read", {"file_path": "a_1/shot.png"})
    assert not allow("Glob", {"pattern": "*", "path": str(root)})
    assert not allow("Grep", {"pattern": "x", "path": str(root)})


# end attachments Task 3
