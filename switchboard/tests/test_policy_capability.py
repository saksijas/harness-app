# switchboard/tests/test_policy_capability.py
"""Role capabilities in the shared policy (M3b Task 4, Review Focus 3).

Failure modes pinned here, written before the code: a read-only role changes
product source through Edit/Write/MultiEdit/NotebookEdit on `src/x.py`, on
`.switchboard/../src/x.py`, on an absolute path, through a symlink
`.switchboard/up -> ..`, through `.switchboard` itself being a symlink, into a
protected dir under the artifacts dir (`.switchboard/.git/x`), or with a
missing / non-string path; a denied edit is turned into an operator question
(it must be a deny: not the operator's to grant from a phone); Bash `sed -i`,
`git commit`, `echo hi > f`, `tee f`, a `;` chain, `cat /etc/hosts`,
`cat ../x`, `~`, `rg --pre`, `git diff --output=f`, `git -c ...`,
`git grep -O`, an option carrying a path (`grep --file=/etc/x`), an unquoted
glob or brace that could expand to `..` (`cat .*/x`, `cat {..,a}/x`), or a
protected dir (`cat .git/config`) is auto-allowed; a repo-allowlisted command
that may write (`uv run pytest`) is auto-allowed for a read-only role; an MCP
tool is auto-allowed; a Skill name with shell junk is auto-allowed; the build
capability drifts from the M2 policy; `.codex`/`.agents` are editable.
"""

from pathlib import Path

import pytest

from switchboard.runtimes.policy import (
    PROTECTED_DIRS,
    Decision,
    decide,
    is_auto_allowed,
    is_path_in_artifacts,
    is_path_inside,
)

CMDS = ("uv run pytest", "git status")


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    (tmp_path / ".switchboard").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / ".switchboard" / "up").symlink_to("..")
    return tmp_path


def test_protected_dirs_now_include_codex_and_agents(cwd: Path) -> None:
    assert {".codex", ".agents"} <= PROTECTED_DIRS
    for p in (".codex/config.toml", ".agents/skills/x/SKILL.md", ".AGENTS/x"):
        assert not is_path_inside(cwd, p)
        assert decide("Edit", {"file_path": p}, cwd, CMDS, "build").kind == "ask"


@pytest.mark.parametrize(
    "path, ok",
    [
        (".switchboard/plan.md", True),
        (".switchboard/sub/dir/notes.md", True),
        ("src/x.py", False),
        (".switchboard/../src/x.py", False),
        ("/etc/hosts", False),
        (".switchboard", False),
        (".switchboard/up/src/x.py", False),
        (".switchboard/.git/x", False),
        (".switchboard/.Claude/settings.json", False),
        ("~/x", False),
        ("", False),
    ],
)
def test_artifacts_path(cwd: Path, path: str, ok: bool) -> None:
    assert is_path_in_artifacts(cwd, path) is ok
    absolute = str(cwd / path) if path and not path.startswith(("/", "~")) else path
    assert is_path_in_artifacts(cwd, absolute) is ok


@pytest.mark.parametrize("raw", [None, 5, ["a"], ".switchboard/a\x00b"])
def test_artifacts_path_never_raises(cwd: Path, raw) -> None:
    assert is_path_in_artifacts(cwd, raw) is False


def test_an_artifacts_dir_that_is_a_symlink_is_never_trusted(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / ".switchboard").symlink_to(tmp_path / "src")
    assert not is_path_in_artifacts(tmp_path, ".switchboard/x.py")


@pytest.mark.parametrize("tool", ["Edit", "Write", "MultiEdit", "NotebookEdit"])
@pytest.mark.parametrize(
    "path, kind",
    [
        (".switchboard/plan.md", "allow"),
        ("src/x.py", "deny"),
        (".switchboard/../src/x.py", "deny"),
        (".switchboard/up/src/x.py", "deny"),
        ("/etc/hosts", "deny"),
        (".claude/settings.json", "deny"),
    ],
)
def test_read_only_edits_are_allowed_only_under_the_artifacts_dir(
    cwd, tool, path, kind
) -> None:
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    d = decide(tool, {key: path}, cwd, CMDS, "read_only")
    assert d.kind == kind
    assert (d.reason != "") is (kind == "deny")


@pytest.mark.parametrize(
    "tool_input",
    [
        {},
        {"file_path": 5},
        {"file_path": None},
        {"file_path": ["a"]},
        {"file_path": ".switchboard/a.md", "path": "src/x.py"},
    ],
)
def test_malformed_edit_input_is_denied(cwd, tool_input) -> None:
    assert decide("Write", tool_input, cwd, CMDS, "read_only").kind == "deny"


@pytest.mark.parametrize(
    "command, kind",
    [
        ("git status", "allow"),
        ("git diff", "allow"),
        ("git log --oneline -5", "allow"),
        ("ls src", "allow"),
        ("cat src/x.py", "allow"),
        ("rg TODO src", "allow"),
        ("rg 'foo.*bar' src", "allow"),  # a quoted glob char is a pattern
        ("grep -C 3 x src/x.py", "allow"),
        ("uv run pytest -q", "ask"),  # repo-allowlisted, but may write caches
        ("git commit -m x", "ask"),
        ("sed -i s/a/b/ src/x.py", "ask"),
        ("echo hi > f", "ask"),
        ("ls; rm -rf x", "ask"),
        ("tee f", "ask"),
        ("cat /etc/hosts", "ask"),
        ("cat ../x", "ask"),
        ("cat .switchboard/up/../x", "ask"),
        ("cat ~/.ssh/id_rsa", "ask"),
        ("cat .git/config", "ask"),
        ("rg --pre ./evil TODO", "ask"),
        ("rg --pre=./evil TODO", "ask"),
        ("git diff --output=f", "ask"),
        ("git log --output f", "ask"),
        ("git -c core.pager=x status", "ask"),
        ("git grep -O./x y", "ask"),
        ("git grep --open-files-in-pager=x y", "ask"),
        ("grep --file=/etc/passwd x", "ask"),
        ("grep -f/etc/passwd x", "ask"),
        ("cat .*/x", "ask"),
        ("cat ?./x", "ask"),
        ("cat {..,src}/x", "ask"),
        ("cat [.][.]/x", "ask"),
        ("file -C -m src/x", "ask"),
        ("FOO=1 ls", "ask"),
        ("git", "ask"),
        ("", "ask"),
        ("cat 'unterminated", "ask"),
    ],
)
def test_read_only_bash(cwd, command, kind) -> None:
    assert decide("Bash", {"command": command}, cwd, CMDS, "read_only").kind == kind


def test_read_only_bash_with_a_non_string_command_asks(cwd) -> None:
    assert decide("Bash", {"command": ["ls"]}, cwd, CMDS, "read_only").kind == "ask"
    assert decide("Bash", {}, cwd, CMDS, "read_only").kind == "ask"


def test_other_tools_and_reads(cwd) -> None:
    assert decide("Read", {"file_path": "src/x.py"}, cwd, CMDS, "read_only").kind == (
        "allow"
    )
    assert decide("Read", {"file_path": "/etc/hosts"}, cwd, CMDS, "read_only").kind == (
        "ask"
    )
    assert decide("mcp__x__write", {}, cwd, CMDS, "read_only").kind == "ask"
    assert decide("Task", {"prompt": "x"}, cwd, CMDS, "read_only").kind == "ask"
    skill = {"skill": "superpowers:writing-plans"}
    assert decide("Skill", skill, cwd, CMDS, "read_only").kind == "allow"
    assert decide("Skill", skill, cwd, CMDS, "build").kind == "allow"
    assert decide("Skill", {"skill": "a b; rm"}, cwd, CMDS, "build").kind == "ask"
    assert decide("Skill", {"skill": 5}, cwd, CMDS, "read_only").kind == "ask"
    assert decide("AskUserQuestion", {}, cwd, CMDS, "read_only").kind == "allow"


def test_an_unknown_capability_is_treated_as_read_only(cwd) -> None:
    """Fail closed: a typo'd capability must not fall back to `build`."""
    d = decide("Edit", {"file_path": "src/x.py"}, cwd, CMDS, "root")
    assert d.kind == "deny"


def test_build_capability_is_exactly_the_m2_policy(cwd) -> None:
    for tool, inp in [
        ("Edit", {"file_path": "src/x.py"}),
        ("Edit", {"file_path": "/etc/x"}),
        ("Bash", {"command": "uv run pytest -q"}),
        ("Bash", {"command": "rm -rf /"}),
        ("Read", {"file_path": "src/x.py"}),
        ("mcp__x__y", {}),
    ]:
        expected = "allow" if is_auto_allowed(tool, inp, cwd, CMDS) else "ask"
        assert decide(tool, inp, cwd, CMDS, "build") == Decision(expected)


def test_a_missing_artifacts_dir_can_be_created_but_a_file_cannot_stand_in(
    tmp_path: Path,
) -> None:
    """A first read-only Claude run has no .switchboard/ yet: Write creates it."""
    assert is_path_in_artifacts(tmp_path, ".switchboard/plan.md")
    (tmp_path / ".switchboard").write_text("not a dir")
    assert not is_path_in_artifacts(tmp_path, ".switchboard/plan.md")
