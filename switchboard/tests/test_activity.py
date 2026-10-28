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
8. (workspace Task 0) A long run of `[A-Za-z0-9_.-]` broken by `.` or `-`
   (base64url, a JWT, a `sha512-` hash, a minified file) makes a pattern
   backtrack for minutes, which holds the GIL and freezes the daemon.
9. (workspace Task 0) The linear rewrite of the URL `user:pass@` and
   `NAME=value` patterns hides more, or less, than the old patterns did.
10. (workspace Task 0) Text past REDACT_CAP is returned, raw or redacted; the
   cut breaks a UTF-8 character, keeps half of a `NAME=value` line or the
   front of a cut token; or text at or under the cap changes at all.

Redaction policy for password flags: `-p` is a password flag for mysql,
mysqldump, mysqladmin, mariadb, docker, podman, sshpass and mongo(sh); there
the value after it is hidden (over-redacting `docker run -p 80:80`). Elsewhere
`-p` is left alone (`mkdir -p`, `git add -p`, `psql -p 5432`).
"""

import random
import re
import time

import pytest

from switchboard import activity
from switchboard.activity import (
    REDACT_CAP,
    REDACTED,
    SUMMARY_MAX,
    one_line,
    redact,
    summarize_args,
    summarize_tool,
)

# workspace Task 0: secret-shaped fixtures are assembled at run time, so no
# literal token, key or password is ever in the source (the pre-push secret
# scan reads every commit). `_fx` turns each <marker> back into its text.
_FIXTURE = {
    "<ghpat>": "github" + "_pat_", "<ghp>": "gh" + "p_", "<linapi>": "lin_" + "api_",
    "<linoauth>": "lin_" + "oauth_", "<begin>": "-----BE" + "GIN ",
    "<end>": "-----EN" + "D ", "<pk>": "PRIVATE" + " KEY-----",
    "<sklive>": "sk_" + "live_", "<rklive>": "rk_" + "live_",
    "<sktest>": "sk_" + "test_", "<sk>": "s" + "k-", "<akia>": "AK" + "IA",
    "<eyj>": "ey" + "J", "<npm>": "np" + "m_", "<aiza>": "AI" + "za",
    "<xapp>": "xa" + "pp-", "<xox>": "x" + "ox", "<glpat>": "gl" + "pat-",
    "<pw>": "hunter" + "2", "<eq>": "=",
}  # fmt: skip
_FIXTURE_MARKER = re.compile("|".join(map(re.escape, _FIXTURE)))


def _fx(text: str) -> str:
    return _FIXTURE_MARKER.sub(lambda m: _FIXTURE[m.group()], text)


# end workspace Task 0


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
        _fx("GITHUB_TOKEN<eq><ghp>abcdefghijklmnopqrstuvwxyz0123 gh pr list"),
        "export AWS_SECRET_ACCESS_KEY=abc123def456",
        _fx("mysql --password <pw> -e 'select 1'"),
        _fx("curl --token<eq>abcdefghijkl https://api.example.com"),
        'curl -H "Authorization: Bearer abcdefghijklmnop" https://x.io',
        _fx("git clone https://user:<pw>@example.com/repo.git"),
        _fx("echo <sk>abcdefghijklmnopqrstuvwxyz"),
        _fx("echo <akia>ABCDEFGHIJKLMNOP"),
        _fx("echo <eyj>hbGciOiJIUzI1NiJ9.<eyj>zdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl"),
        _fx("curl -u admin:<pw> https://x.io"),
        _fx("curl --user admin:<pw> https://x.io"),
        _fx("curl --user=admin:<pw> https://x.io"),
        _fx("curl -uadmin:<pw> https://x.io"),
        _fx("MY_PWD=<pw> ./run.sh"),
        _fx("DB_PASSWD=<pw> ./run.sh"),
        _fx("mysql -p<pw> -e 'select 1'"),
        _fx("mysql -p <pw> -e 'select 1'"),
        _fx("docker login -u me -p <pw>"),
        _fx('curl -H "Cookie: session=<pw>" https://x.io'),
        _fx("curl -H 'Set-Cookie: sid=<pw>; Path=/' https://x.io"),
        _fx("""curl -d '{"X-Api-Key": "<pw>"}' https://x.io"""),
        _fx("""echo '{"client_secret": "<pw>", "db_pass": 12345<pw>}'"""),
        _fx("aws configure set aws_secret_access_key <pw><pw>"),
        _fx("npm publish --//registry.npmjs.org/:_authToken<eq><npm><pw><pw>abcdef"),
        _fx("echo <npm><pw><pw>abcdef"),
        _fx("echo <sklive><pw><pw>abcdef"),
        _fx("echo <rklive><pw><pw>abcdef"),
        _fx("echo <sktest><pw><pw>abcdef"),
        _fx("echo <aiza>SyHunter2Hunter2Hunter2Hunter2abcd"),
        _fx("echo <xapp>1-A0123-4567-<pw><pw>"),
        _fx("DB_PASS=<pw> ./run.sh"),
        _fx("OPENAI_KEY=<pw> python x.py"),
        _fx("echo <begin>RSA <pk><pw><end>RSA <pk>"),
    ],
)
def test_credentials_are_redacted(command):
    summary = summarize_tool("Bash", {"command": command})
    assert REDACTED in summary
    for secret in (_fx("<pw>"), "abcdefghijklmnop", "abc123def456",
                   _fx("<ghp>"), _fx("<sk>abc"), _fx("<akia>ABC"),
                   "c2lnbmF0dXJl", "Hunter2Hunter2"):  # fmt: skip
        assert secret not in summary, summary


def test_a_heredoc_body_and_later_lines_are_never_stored():
    command = _fx(
        "cat > .env <<'EOF'\nSTRIPE_KEY=<sklive>abcdefghijklmnop\nPLAIN=hello\nEOF"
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
        {"url": _fx("https://me:<pw>@api.example.com:8443/v1/x?key=<aiza>HUNTER#frag")},
    )
    assert summary == "https://api.example.com:8443/v1/x"
    assert summarize_tool("WebFetch", {"url": _fx("example.com/p?token<eq><pw>")}) == (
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
            "text": _fx("use TOKEN<eq>abc123456789 ") + "y" * 200,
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


# workspace Task 0
# The patterns before the linear rewrite, kept as the reference: the new
# _SECRETS[1], [2], [3], [6] and _TOKENS must give the same matches on every
# input.
_OLD_URL_AUTH = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^/\s@]+)(@)")
_OLD_NAME_VALUE = re.compile(
    r"(?i)\b([A-Z0-9_.-]*(?:TOKEN|SECRET|PASS|PWD|API[_-]?KEY|"
    r"ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CREDENTIALS?|AUTH|_KEY)[A-Z0-9_.-]*"
    r"\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)"
)
_OLD_JSON_KEY = re.compile(
    r"(?i)(\"[^\"\n]*(?:key|token|secret|pass|auth)[^\"\n]*\"\s*:\s*)"
    r"(\"[^\"\n]*\"|[^\s,}\]]+)"
)
_OLD_PASSWORD_FLAG = re.compile(
    r"(\b(?:mysql|mysqldump|mysqladmin|mariadb|docker|podman|sshpass|"
    r"mongosh?)\b[^;&|\n]*?\s-p\s?)(\S+)"
)
_OLD_TOKENS = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{10,}|[sr]k_(?:live|test)_[A-Za-z0-9]{8,}|"
    r"AIza[0-9A-Za-z_-]{16,}|xapp-[A-Za-z0-9-]{10,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    r"\.[A-Za-z0-9_-]+)"
)
_OLD = {1: _OLD_URL_AUTH, 2: _OLD_NAME_VALUE, 3: _OLD_JSON_KEY, 6: _OLD_PASSWORD_FLAG}


def _old_redact(text: str) -> str:
    """activity.redact as it was before the rewrite (and before the cap)."""
    text = activity._PRIVATE_KEY.sub(REDACTED, text)
    text = _OLD_TOKENS.sub(REDACTED, text)
    for i, pattern in enumerate(activity._SECRETS):
        text = _OLD.get(i, pattern).sub(activity._hide, text)
    return text


# Recorded from activity.redact before the rewrite (commit ff2f4ac8).
_GOLDEN = [
    (
        _fx("GITHUB_TOKEN<eq><ghp>abcdefghijklmnopqrstuvwxyz0123 gh pr list"),
        _fx("GITHUB_TOKEN<eq>*** gh pr list"),
    ),
    ("export AWS_SECRET_ACCESS_KEY=abc123def456", "export AWS_SECRET_ACCESS_KEY=***"),
    (_fx("MY_PWD=<pw> ./run.sh"), "MY_PWD=*** ./run.sh"),
    ("OPENAI_KEY = 'two words' rest", "OPENAI_KEY = *** rest"),
    ('DB_PASS: "quoted value" next', "DB_PASS: *** next"),
    ('DB_PASS="unclosed value', "DB_PASS=*** value"),
    ("API-KEY:x API_KEY= y apikey=z", "API-KEY:*** API_KEY= *** apikey=***"),
    (
        "access.key=1 private-key=2 credentials=3 credential=4 auth=5",
        "access.key=1 private-key=*** credentials=*** credential=*** auth=***",
    ),
    (_fx("foo=TOKEN<eq>abc"), _fx("foo=TOKEN<eq>***")),
    (_fx("a.TOKEN<eq>x b-SECRET=y"), _fx("a.TOKEN<eq>*** b-SECRET=***")),
    (
        _fx("éTOKEN.x=1 éTOKEN<eq>2 é.TOKEN<eq>3"),
        _fx("éTOKEN.x=1 éTOKEN<eq>2 é.TOKEN<eq>***"),
    ),
    ("x.secret.y.z=hidden .pass=v -auth=w", "x.secret.y.z=*** .pass=*** -auth=***"),
    (_fx("TOKEN<eq>"), _fx("TOKEN<eq>")),
    (_fx("TOKEN<eq>   "), _fx("TOKEN<eq>   ")),
    ("TOKEN = \n value", "TOKEN = \n ***"),
    ("TOKEN:=abc PASS==x", "TOKEN:*** PASS=***"),
    (
        _fx("token_value=1 mytoken<eq>2 notoken<eq>3"),
        _fx("token_value=*** mytoken<eq>*** notoken<eq>***"),
    ),
    ("pas\u017fword=x \u017fecret=y", "pas\u017fword=*** \u017fecret=***"),
    (
        _fx("TOKEN<eq>'a' 'b' SECRET=\"c\"d PASS=\"e\"AUTH=f"),
        _fx("TOKEN<eq>*** 'b' SECRET=***d PASS=***AUTH=***"),
    ),
    ("name: value\nTOKEN: line2\nplain: text", "name: value\nTOKEN: ***\nplain: text"),
    (
        _fx("git clone https://user:<pw>@example.com/repo.git"),
        "git clone https://user:***@example.com/repo.git",
    ),
    (
        "https://me:pw@a.b/c http://u:p@x ftp://a:b:c@host",
        "https://me:***@a.b/c http://u:***@x ftp://a:***@host",
    ),
    (
        "9abc://u:p@host 1.a://u:p@host +x://u:p@h",
        "9abc://u:p@host 1.a://u:***@host +x://u:***@h",
    ),
    (
        "svn+ssh://user:pass@host/path git+https://u:p@h",
        "svn+ssh://user:***@host/path git+https://u:***@h",
    ),
    ("a.b.c://user:secret@host x-y://u:v@w", "a.b.c://user:***@host x-y://u:***@w"),
    (
        "https://user@host https://user:@host https://:pw@host",
        "https://user@host https://user:@host https://:pw@host",
    ),
    ("https://u:p/q@host https://u:p q@host", "https://u:p/q@host https://u:p q@host"),
    ("éa://u:p@h ._a://u:p@h", "éa://u:p@h ._a://u:p@h"),
    ("a://b://c:d@e", "a://b://c:***@e"),
    ("Authorization: Bearer abcdefghijklmnop", "Authorization: *** ***"),
    (
        _fx('curl -H "Cookie: session=<pw>" https://x.io'),
        'curl -H "Cookie: ***" https://x.io',
    ),
    (
        _fx('echo \'{"client_secret": "<pw>", "db_pass": 12345<pw>}\''),
        'echo \'{"client_secret": ***, "db_pass": ***}\'',
    ),
    (_fx("mysql -p<pw> -e 'select 1'"), "mysql -p*** -e 'select 1'"),
    ("docker run -p 80:80 img", "docker run -p *** img"),
    (
        _fx("aws configure set aws_secret_access_key <pw><pw>"),
        "aws configure set aws_secret_access_key ***",
    ),
    (
        _fx("curl -u admin:<pw> --password<eq>x --token y"),
        _fx("curl -u *** --password<eq>*** --token ***"),
    ),
    (_fx("echo <linapi>abcdefghijkl <linoauth>ABCDEFGH1234"), "echo *** ***"),
    (
        _fx("<begin>RSA <pk>\nabc\n<end>RSA <pk> after"),
        "*** after",
    ),
    (_fx("<begin><pk>\nno end line"), "***"),
    (_fx("<eyj>hbGciOiJIUzI1NiJ9.<eyj>zdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl"), "***"),
    (
        _fx("sha512-abc.def-ghi.TOKEN<eq>x integrity sha512-Zm9v.YmFy-YmF6=="),
        _fx("sha512-abc.def-ghi.TOKEN<eq>*** integrity sha512-Zm9v.YmFy-YmF6=="),
    ),
    (
        _fx("a.b-c.a.b-c.a.b-c.TOKEN<eq>secret a.b-c."),
        _fx("a.b-c.a.b-c.a.b-c.TOKEN<eq>*** a.b-c."),
    ),
    (
        "a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.",
        "a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.a.b-c.",
    ),
    ("module.sub.pkg.token.attr = value", "module.sub.pkg.token.attr = ***"),
    (
        "2024-01-01T00:00:00Z INFO auth ok user=bob pass=1",
        "2024-01-01T00:00:00Z INFO auth ok user=bob pass=***",
    ),
    ("plain words without anything", "plain words without anything"),
    ("", ""),
    ("=:= : =", "=:= : ="),
    ("TOKEN\t=\tval\tPASS\n=\nval2", "TOKEN\t=\t***\tPASS\n=\n***"),
]


@pytest.mark.parametrize(("text", "expected"), _GOLDEN)
def test_redaction_output_is_unchanged_by_the_rewrite(text, expected):
    assert redact(text) == expected
    assert _old_redact(text) == expected


def _spans(pattern, text):
    return [(m.span(), m.groups()) for m in pattern.finditer(text)]


_PIECES = (
    "a", "B", "z", "9", "_", ".", "-", "+", ":", "/", "@", "=", " ", "\t", "\n",
    '"', "'", "é", "\u017f", "\u0131", "\u212a", "TOKEN", "secret", "Pass", "pwd",
    "api-key", "API_KEY",
    "access_key", "private-key", "credential", "auth", "_key", "KEY", "://",
    "https://", "u:p@", "user:", "@host", _fx(".TOKEN<eq>"), "-x.", "a.b-c.", "=", ": ",
    ",", "}", "]", "key", '"key', '": ', '"a b"', "docker", "mysql", "mysqldump",
    "mongo", "mongosh", "xmysql", " -p", "-p", "-p ", ";", "&", "|", _fx("<eyj>"),
    _fx("<eyj>hbGciOiJ"), "abcdefghij", "0123456789", _fx("<sk>"), _fx("<ghp>"),
    _fx("<xox>b-"), _fx("<aiza>"), _fx("<sklive>"), _fx("<akia>"), _fx("<glpat>"),
    _fx("<npm>"), _fx("<ghpat>"), "ABCDEFGHIJKLMNOP",
)  # fmt: skip


def _fuzz_inputs(n: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    return [
        "".join(rng.choice(_PIECES) for _ in range(rng.randint(0, 60)))
        for _ in range(n)
    ]


@pytest.mark.parametrize("index", [1, 2, 3, 6, "tokens"])
def test_the_linear_patterns_match_exactly_where_the_old_ones_did(index):
    if index == "tokens":
        new, old, repl = activity._TOKENS, _OLD_TOKENS, REDACTED
    else:
        new, old, repl = activity._SECRETS[index], _OLD[index], activity._hide
    seed = 99 if index == "tokens" else index
    texts = [text for text, _ in _GOLDEN] + _fuzz_inputs(4000, seed=seed)
    for text in texts:
        # finditer is what workflow.exfil_scan reads (spans and group 2).
        assert _spans(new, text) == _spans(old, text), text
        assert new.sub(repl, text) == old.sub(repl, text), text


def test_the_whole_redaction_matches_the_old_one_on_fuzzed_input():
    for text in _fuzz_inputs(2000, seed=7):
        assert redact(text) == _old_redact(text), text


def test_exfil_scan_still_reads_the_name_value_pattern_as_code():
    from switchboard.workflow import exfil_scan

    assert {2, 3} == exfil_scan._CODE_PATTERNS


_PATHOLOGICAL = {
    "dotted": "a.b-c.",
    "dashed": "ab-cd-",
    "dotted url scheme": "a.b+c.",
    "dotted names": "x.TOKENy.",
    # Lines, so that redact keeps (and so runs on) the first 256 KiB.
    "dotted lines": "a.b-c." * 1000 + "\n",
}


@pytest.mark.parametrize("unit", list(_PATHOLOGICAL.values()), ids=list(_PATHOLOGICAL))
def test_pathological_input_is_redacted_in_linear_time(unit):
    # Before the rewrite, 25 KB of `a.b-c.` took 14 s and 100 KB took 376 s.
    mib = unit * (2**20 // len(unit))
    for index in (1, 2):
        start = time.perf_counter()
        activity._SECRETS[index].sub(activity._hide, mib)
        assert time.perf_counter() - start < 2.0, index
    start = time.perf_counter()
    redact(mib)
    assert time.perf_counter() - start < 2.0


# One adversarial line per pattern (what made each old regex, or a
# plausible rewrite of it, backtrack): every pattern on 256 KiB of it, and
# redact on all of it (at the cap, so nothing is cut), well under a second.
_ADVERSARIAL = [
    (0, "token "), (0, "bearer" + " " * 100 + "x"),
    (1, "a.b+c."), (1, "a://b"), (2, "a.b-c."), (2, "TOKEN" + " " * 50),
    (3, '"' + "key " * 1000), (3, '"key" ,'), (3, '"key": "'),
    (4, "cookie "), (4, "cookie:" + " " * 50),
    (5, " -u"), (5, " -u" + "x" * 100), (5, " -u" + " " * 100),
    (6, "docker "), (6, "mysql -p "), (6, "docker\n"),
    (7, "aws configure set "), (7, "aws  configure  set x "),
    (8, "--token "), (8, _fx('--token<eq> "x ')), (8, "-auth" + " " * 50),
    (9, _fx("<linapi>")),
    ("tokens", _fx("<eyj>-")), ("tokens", _fx("<eyj>aaaaaaaaaaaa.<eyj>-")),
    ("tokens", _fx("<sk>")),
    ("tokens", _fx("<xox>b-")), ("tokens", _fx("<ghp>")),
    ("private key", _fx("<begin>A PRIVATE KEY")), ("private key", _fx("<end>A")),
    ("private key", _fx("<begin><pk>") + _fx("<end>") * 100),
]  # fmt: skip


@pytest.mark.parametrize(
    ("target", "unit"),
    _ADVERSARIAL,
    ids=[f"{target}-{i}" for i, (target, _) in enumerate(_ADVERSARIAL)],
)
def test_every_pattern_is_linear_on_adversarial_input(target, unit):
    text = (unit * (REDACT_CAP // len(unit) + 1))[:REDACT_CAP]
    if target == "tokens":
        run = lambda: activity._TOKENS.sub(REDACTED, text)  # noqa: E731
    elif target == "private key":
        run = lambda: activity._PRIVATE_KEY.sub(REDACTED, text)  # noqa: E731
    else:
        run = lambda: activity._SECRETS[target].sub(activity._hide, text)  # noqa: E731
    for fn in (run, lambda: redact(text)):
        start = time.perf_counter()
        fn()
        assert time.perf_counter() - start < 0.5


def _marker(dropped: int) -> str:
    return (
        f"\n[switchboard: {dropped} bytes past the 256 KB redaction limit "
        "were not kept]"
    )


def test_text_at_or_under_the_cap_is_redacted_as_before():
    assert REDACT_CAP == 256 * 1024
    line = _fx("TOKEN<eq><pw> plain words\n")
    at_cap = (line * (REDACT_CAP // len(line) + 1))[:REDACT_CAP]
    assert len(at_cap.encode()) == REDACT_CAP
    assert redact(at_cap) == _old_redact(at_cap)
    assert "[switchboard:" not in redact(at_cap)
    wide = "é" * (REDACT_CAP // 2)  # two bytes each: exactly at the cap
    assert redact(wide) == wide


def test_text_past_the_cap_is_cut_back_to_a_newline():
    head = "x" * (REDACT_CAP - 100) + "\n"
    text = (
        head + _fx('TOKEN<eq>"two words that cross the cut ') + "y" * 200 + '"\nAFTER'
    )
    out = redact(text)
    assert out == "x" * (REDACT_CAP - 100) + _marker(len(text) - (REDACT_CAP - 100))
    assert "TOKEN" not in out and "two words" not in out and "AFTER" not in out


def test_without_a_newline_the_cut_drops_the_trailing_token():
    words = "word " * (REDACT_CAP // 5 - 10)
    text = words + _fx("<ghp>") + "a" * 1000 + " tail"
    out = redact(text)
    kept = words[:-1]  # up to the last whitespace before the cut
    assert out == kept + _marker(len(text) - len(kept))
    assert _fx("<ghp>") not in out and "tail" not in out


def test_a_newline_too_far_back_does_not_count():
    text = "a\n" + "word " * (REDACT_CAP // 5) + "end"
    kept = "a\n" + "word " * (REDACT_CAP // 5 - 1) + "word"  # not back to "a"
    assert redact(text) == kept + _marker(len(text) - len(kept))


def test_a_single_giant_blob_leaves_only_the_marker():
    blob = "Zm9v" * (REDACT_CAP // 2)
    assert redact(blob) == _marker(len(blob))


def test_the_cut_never_breaks_a_utf8_character():
    text = "x" * (REDACT_CAP - 1) + "€" + " rest"  # "€" is 3 bytes across the cap
    out = redact(text)
    # The cut lands before "€"; with no whitespace, that blob goes too.
    assert out == _marker(len(text.encode()))
    text = "x " * ((REDACT_CAP - 2) // 2) + "€€" + " rest"
    out = redact(text)
    out.encode()  # valid text
    assert "€" not in out and "rest" not in out
    assert out == "x " * ((REDACT_CAP - 2) // 2 - 1) + "x" + _marker(
        len(text.encode()) - (REDACT_CAP - 3)
    )


def test_a_private_key_that_starts_before_the_cut_stays_hidden():
    text = _fx("log\n<begin><pk>\n") + "QUJD\n" * (REDACT_CAP // 4)
    out = redact(text)
    assert out.startswith("log\n" + REDACTED + "\n[switchboard: ")
    assert "QUJD" not in out


def test_lone_surrogates_are_not_an_error():
    assert redact(_fx("TOKEN<eq>\ud800x")) == _fx("TOKEN<eq>***")
    big = "\ud800 " * REDACT_CAP
    assert redact(big).endswith("redaction limit were not kept]")


_STRADDLING = [
    # (prefix before the cut, the value that crosses it)
    ("word ", _fx('TOKEN<eq>"alpha bravo charlie delta echo foxtrot golf hotel"')),
    ("word ", "--password 'alpha bravo charlie delta echo foxtrot golf'"),
    ("word ", '{"db_password": "alpha bravo charlie delta echo foxtrot golf"}'),
    ("line\n", _fx('TOKEN<eq>"alpha bravo\ncharlie delta\necho foxtrot\ngolf hotel"')),
]


@pytest.mark.parametrize(("unit", "value"), _STRADDLING)
def test_a_quoted_value_across_the_cut_is_hidden_whole(unit, value):
    # The value starts 40 bytes before the cut, so the cut lands inside it.
    head = unit * ((REDACT_CAP - 40) // len(unit))
    out = redact(head + value + " tail")
    assert out.endswith(" were not kept]")
    for word in ("alpha", "bravo", "charlie", "delta", "echo", "golf", "tail"):
        assert word not in out, out[-200:]
    assert REDACTED in out[-200:]


# end workspace Task 0
