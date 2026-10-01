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
5. File content travels through Bash (a heredoc body, a later line) and is
   stored because newlines were flattened into one line.
6. A URL's query string, fragment or user:pass@ (WebFetch) is stored.
7. Free text typed by the user to the orchestrator (body, text) is stored in
   the feed instead of just its size.

Redaction policy for password flags: `-p` is a password flag for mysql,
mysqldump, mysqladmin, mariadb, docker, podman, sshpass and mongo(sh); there
the value after it is hidden (over-redacting `docker run -p 80:80`). Elsewhere
`-p` is left alone (`mkdir -p`, `git add -p`, `psql -p 5432`).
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
        "curl -u admin:hunter2 https://x.io",
        "curl --user admin:hunter2 https://x.io",
        "curl --user=admin:hunter2 https://x.io",
        "curl -uadmin:hunter2 https://x.io",
        "MY_PWD=hunter2 ./run.sh",
        "DB_PASSWD=hunter2 ./run.sh",
        "mysql -phunter2 -e 'select 1'",
        "mysql -p hunter2 -e 'select 1'",
        "docker login -u me -p hunter2",
        'curl -H "Cookie: session=hunter2" https://x.io',
        "curl -H 'Set-Cookie: sid=hunter2; Path=/' https://x.io",
        """curl -d '{"X-Api-Key": "hunter2"}' https://x.io""",
        """echo '{"client_secret": "hunter2", "db_pass": 12345hunter2}'""",
        "aws configure set aws_secret_access_key hunter2hunter2",
        "npm publish --//registry.npmjs.org/:_authToken=npm_hunter2hunter2abcdef",
        "echo npm_hunter2hunter2abcdef",
        "echo sk_live_hunter2hunter2abcdef",
        "echo rk_live_hunter2hunter2abcdef",
        "echo sk_test_hunter2hunter2abcdef",
        "echo AIzaSyHunter2Hunter2Hunter2Hunter2abcd",
        "echo xapp-1-A0123-4567-hunter2hunter2",
        "DB_PASS=hunter2 ./run.sh",
        "OPENAI_KEY=hunter2 python x.py",
        "echo -----BEGIN RSA PRIVATE KEY-----hunter2-----END RSA PRIVATE KEY-----",
    ],
)
def test_credentials_are_redacted(command):
    summary = summarize_tool("Bash", {"command": command})
    assert REDACTED in summary
    for secret in ("hunter2", "abcdefghijklmnop", "abc123def456", "ghp_",
                   "sk-abc", "AKIAABC", "c2lnbmF0dXJl", "Hunter2Hunter2"):  # fmt: skip
        assert secret not in summary, summary


def test_a_heredoc_body_and_later_lines_are_never_stored():
    command = (
        "cat > .env <<'EOF'\nSTRIPE_KEY=sk_live_abcdefghijklmnop\nPLAIN=hello\nEOF"
    )
    summary = summarize_tool("Bash", {"command": command})
    assert summary == "cat > .env"
    assert summarize_tool("Bash", {"command": "ls\nPLAIN_BODY_LINE"}) == "ls"
    assert summarize_tool("Bash", {"command": "tee x <<<'PLAIN_BODY'"}) == "tee x"
    assert summarize_tool("Bash", {"command": "\n\ncat <<EOF\nbody"}) == "cat"


def test_harmless_p_flags_survive():
    for command in (
        "mkdir -p build/out",
        "git add -p",
        "psql -p 5432 -d app",
        "git push -u origin main",
        "git push -u origin feature/x",
    ):
        assert summarize_tool("Bash", {"command": command}) == command


def test_web_fetch_keeps_only_scheme_host_and_path():
    summary = summarize_tool(
        "WebFetch",
        {"url": "https://me:hunter2@api.example.com:8443/v1/x?key=AIzaHUNTER#frag"},
    )
    assert summary == "https://api.example.com:8443/v1/x"
    assert summarize_tool("WebFetch", {"url": "example.com/p?token=hunter2"}) == (
        "example.com/p"
    )
    assert summarize_tool("WebFetch", {"url": "http://[bad"}) == ""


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
            "body": "secret plan",
            "nested": {"x": 1},
        }
    )
    # Free text (body, text) is recorded as its size only, never its content.
    assert summary == (
        "body=11 chars start=True task_ids=[2] text=223 chars title=Fix README"
    )
    assert "abc123456789" not in summary and "nested" not in summary
    assert summarize_args("oops") == ""
