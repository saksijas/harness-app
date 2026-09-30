from pathlib import Path

from switchboard.runtimes.policy import is_auto_allowed

CWD = Path("/wt/app/t_1")
CMDS = ("uv run pytest", "git status")


def test_read_only_tools_allowed():
    assert is_auto_allowed("Grep", {"pattern": "x"}, CWD, CMDS)
    assert is_auto_allowed("Read", {"file_path": "/wt/app/t_1/a.py"}, CWD, CMDS)


def test_edits_inside_worktree_only():
    assert is_auto_allowed("Edit", {"file_path": "/wt/app/t_1/a.py"}, CWD, CMDS)
    assert is_auto_allowed("Write", {"file_path": "src/b.py"}, CWD, CMDS)
    assert not is_auto_allowed("Edit", {"file_path": "/etc/passwd"}, CWD, CMDS)
    assert not is_auto_allowed("Write", {"file_path": "../../x"}, CWD, CMDS)
    assert not is_auto_allowed("Read", {"file_path": "/home/me/.ssh/id_rsa"}, CWD, CMDS)


def test_bash_prefix_without_metacharacters():
    assert is_auto_allowed("Bash", {"command": "uv run pytest -q"}, CWD, CMDS)
    assert is_auto_allowed("Bash", {"command": "git status"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "git statusx"}, CWD, CMDS)
    assert not is_auto_allowed(
        "Bash", {"command": "uv run pytest; rm -rf ~"}, CWD, CMDS
    )
    assert not is_auto_allowed(
        "Bash", {"command": "uv run pytest $(curl x)"}, CWD, CMDS
    )
    assert not is_auto_allowed("Bash", {"command": "git push"}, CWD, CMDS)


def test_unknown_tools_ask():
    assert not is_auto_allowed("WebFetch", {"url": "https://x"}, CWD, CMDS)


def test_sibling_prefix_and_dotdot_escape_denied():
    assert not is_auto_allowed("Edit", {"file_path": "/wt/app/t_10/a.py"}, CWD, CMDS)
    assert not is_auto_allowed("Edit", {"file_path": "a/../../t_2/x"}, CWD, CMDS)
    assert not is_auto_allowed("Grep", {"pattern": "x", "path": "/etc"}, CWD, CMDS)


def test_symlink_escape_denied(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / "link").symlink_to(outside)
    assert not is_auto_allowed("Write", {"file_path": "link/x"}, wt, ())


def test_bash_edge_cases_denied():
    assert not is_auto_allowed("Bash", {"command": ""}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "git status"}, CWD, ())
    assert not is_auto_allowed("Bash", {"command": "git status\nrm -rf /"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "git status `id`"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "git status > /etc/x"}, CWD, CMDS)
    assert not is_auto_allowed("Bash", {"command": "git status && ls"}, CWD, CMDS)


def test_tilde_paths_not_auto_allowed():
    assert not is_auto_allowed("Read", {"file_path": "~/.ssh/id_rsa"}, CWD, CMDS)
    assert not is_auto_allowed("Write", {"file_path": "~/.zshrc"}, CWD, CMDS)
    assert not is_auto_allowed("Grep", {"pattern": "x", "path": "~"}, CWD, CMDS)
    assert not is_auto_allowed("Glob", {"pattern": "~/.ssh/*"}, CWD, CMDS)


def test_bash_with_tilde_anywhere_denied():
    assert not is_auto_allowed(
        "Bash", {"command": "uv run pytest ~/evil.py"}, CWD, CMDS
    )
    assert not is_auto_allowed("Bash", {"command": "git status a~b"}, CWD, CMDS)


def test_claude_and_git_dirs_never_auto_allowed(tmp_path):
    for tool in ("Read", "Edit", "Write"):
        for p in (
            ".claude/settings.json",
            ".claude/hooks/x",
            ".claude",
            ".git/config",
            ".git",
            "sub/../.claude/settings.local.json",
            str(tmp_path / ".git" / "HEAD"),
        ):
            assert not is_auto_allowed(tool, {"file_path": p}, tmp_path, CMDS), (
                tool,
                p,
            )
    assert not is_auto_allowed("Grep", {"pattern": "x", "path": ".git"}, tmp_path, CMDS)
    # .git as a file (worktrees) and lookalike names
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / ".git").write_text("gitdir: x")
    assert not is_auto_allowed("Read", {"file_path": "wt/.git"}, tmp_path, CMDS)
    assert is_auto_allowed("Edit", {"file_path": ".github/x.yml"}, tmp_path, CMDS)
    assert is_auto_allowed("Edit", {"file_path": ".gitignore"}, tmp_path, CMDS)
    assert is_auto_allowed("Edit", {"file_path": "claude/x.md"}, tmp_path, CMDS)


def test_glob_grep_pattern_checked_like_a_path():
    assert not is_auto_allowed("Glob", {"pattern": "/Users/*/.ssh/*"}, CWD, CMDS)
    assert not is_auto_allowed("Glob", {"pattern": "../../*"}, CWD, CMDS)
    assert not is_auto_allowed("Grep", {"pattern": "/etc/*"}, CWD, CMDS)
    assert is_auto_allowed("Glob", {"pattern": "**/*.py"}, CWD, CMDS)
    assert is_auto_allowed("Grep", {"pattern": "def foo"}, CWD, CMDS)


def test_edit_tools_without_path_fail_closed():
    for tool in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
        assert not is_auto_allowed(tool, {}, CWD, CMDS)
        assert not is_auto_allowed(tool, {"file_path": 5}, CWD, CMDS)
