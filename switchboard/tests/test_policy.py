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
