"""Tool-call summaries for the live activity feed.

Failure modes pinned here:
1. A Write/Edit call's file content, or an MCP tool's argument values, end up
   in the event log and on the dashboard.
2. A command carrying a credential (an env assignment, a --password flag, a
   bearer header, a token in a URL, a well-known token shape) is stored and
   streamed verbatim.
3. A multi-line or huge command bloats every event row and breaks the
   one-line feed.
4. A malformed tool input (not a dict, a non-string field) raises inside the
   runtime's message pump, which would fail the run.
"""

import pytest

from switchboard.activity import (
    REDACTED,
    SUMMARY_MAX,
    one_line,
    redact,
    summarize_args,
    summarize_tool,
)


@pytest.mark.parametrize(
    ("tool", "tool_input", "summary"),
    [
        ("Bash", {"command": "uv run pytest -q"}, "uv run pytest -q"),
        ("Read", {"file_path": "src/app.py"}, "src/app.py"),
        ("Write", {"file_path": "a.py", "content": "API_KEY = 'x'"}, "a.py"),
        ("Edit", {"file_path": "a.py", "old_string": "x", "new_string": "y"}, "a.py"),
        ("Glob", {"pattern": "**/*.py"}, "**/*.py"),
        ("Grep", {"pattern": "TODO", "path": "src"}, "TODO in src"),
        ("TodoWrite", {"todos": [{}, {}]}, "2 todos"),
        ("AskUserQuestion", {"questions": [{}]}, "1 question(s)"),
        ("mcp__db__query", {"sql": "select secret", "db": "prod"}, "db, sql"),
        ("Bash", "not a dict", ""),
        ("Bash", {"command": ["ls"]}, ""),
    ],
)
def test_summaries_name_the_target_never_the_content(tool, tool_input, summary):
    assert summarize_tool(tool, tool_input) == summary


@pytest.mark.parametrize(
    "command",
    [
        "GITHUB_TOKEN=ghp_abcdefghijklmnopqrstuvwxyz0123 gh pr list",
        "export AWS_SECRET_ACCESS_KEY=abc123def456",
        "mysql --password hunter2 -e 'select 1'",
        "curl --token=abcdefghijkl https://api.example.com",
        'curl -H "Authorization: Bearer abcdefghijklmnop" https://x.io',
        "git clone https://user:hunter2@example.com/repo.git",
        "echo sk-abcdefghijklmnopqrstuvwxyz",
        "echo AKIAABCDEFGHIJKLMNOP",
        "echo eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl",
    ],
)
def test_credentials_are_redacted(command):
    summary = summarize_tool("Bash", {"command": command})
    assert REDACTED in summary
    for secret in ("hunter2", "abcdefghijklmnop", "abc123def456", "ghp_",
                   "sk-abc", "AKIAABC", "c2lnbmF0dXJl"):  # fmt: skip
        assert secret not in summary, summary


def test_summaries_are_one_bounded_line():
    long = "echo " + "x" * 1000 + "\n\nrm -rf build"
    summary = summarize_tool("Bash", {"command": long})
    assert "\n" not in summary and len(summary) == SUMMARY_MAX
    assert summary.endswith("…")
    assert one_line("a\n  b\tc") == "a b c"


def test_ordinary_text_is_left_alone():
    assert redact("git commit -m 'fix the author list'") == (
        "git commit -m 'fix the author list'"
    )


def test_orchestrator_args_are_short_and_redacted():
    summary = summarize_args(
        {
            "title": "Fix README",
            "start": True,
            "task_ids": ["t_1", "t_2"],
            "text": "use TOKEN=abc123456789 " + "y" * 200,
            "nested": {"x": 1},
        }
    )
    assert summary.startswith("start=True task_ids=[2] text=use TOKEN=***")
    assert summary.endswith("title=Fix README")
    assert "abc123456789" not in summary and "nested" not in summary
    assert summarize_args("oops") == ""
