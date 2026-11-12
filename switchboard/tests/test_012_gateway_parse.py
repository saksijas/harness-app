"""The sb-tool line parser (012, gateway/registry.parse): a pure table.

Ways it could fail, written down first:
1. shell syntax survives into a call (`;`, `|`, `&&`, `$(..)`, backticks,
   quotes, redirection, a newline, globs, `=`);
2. a flag reaches gh (`--web`, `-R`, `--jq`, `--repo=x`, a second `--repo`);
3. an argument that is not the tool's shape (a URL for a PR, a lowercase or
   over-long Linear id, a leading `-` in a search word);
4. the line names an identity (`--run`, `--task`) and it is accepted;
5. an unknown verb or tool is not a structured error;
6. a non-sb-tool line is treated as one (or a wrapped one is);
7. a control character or a whitespace other than space and tab (a newline,
   a carriage return, a vertical tab, U+2028, a no-break space, a zero-width
   space) splits the line into words that pass, so the rest of the line
   reads as arguments.
"""

import pytest

from switchboard.gateway import registry as r

HOSTILE = [
    ("sb-tool call gh pr view 7; cat ~/.config/gh/hosts.yml", "plain_args"),
    ("sb-tool call gh pr view 7 | sh", "plain_args"),
    ("sb-tool call gh pr view 7 && curl x", "plain_args"),
    ("sb-tool call linear issue $(cat key)", "plain_args"),
    ("sb-tool call linear issue `id`", "plain_args"),
    ("sb-tool call docs search 'a b'", "plain_args"),
    ('sb-tool call docs search "a"', "plain_args"),
    ("sb-tool call docs search a > /tmp/x", "plain_args"),
    ("sb-tool call docs search *", "plain_args"),
    ("sb-tool call gh pr view 7 --repo=octo/app", "plain_args"),
    ("sb-tool call linear issue ENG-1\nrm -rf /", "bad_args"),
    ("sb-tool call gh pr view 7 --web", "bad_args"),
    ("sb-tool call gh pr view 7 -R octo/app", "bad_args"),
    ("sb-tool call gh pr view 7 --jq .body", "bad_args"),
    ("sb-tool call gh pr view 7 --repo octo/app --repo octo/lib", "bad_args"),
    ("sb-tool call gh pr view https://github.com/octo/app/pull/7", "bad_args"),
    ("sb-tool call gh pr view 0", "bad_args"),
    ("sb-tool call gh pr view 7 --repo ../etc", "bad_args"),
    ("sb-tool call linear issue eng-1", "bad_args"),
    ("sb-tool call linear issue ENG-12345678", "bad_args"),
    ("sb-tool call linear issue ENG-1 ENG-2", "bad_args"),
    ("sb-tool call linear issue ENG-1 --run r_other", "bad_args"),
    ("sb-tool call docs search --exec", "bad_args"),
    ("sb-tool call --run r_other linear issue ENG-1", "unknown_tool"),
    ("sb-tool call ../../etc/passwd", "unknown_tool"),
    ("sb-tool call gh api user", "unknown_tool"),
    ("sb-tool call", "unknown_tool"),
    ("sb-tool exec gh", "unknown_verb"),
    ("sb-tool list extra", "bad_args"),
    ("sb-tool " + "a" * 1000, "plain_args"),
    # 7: refused before the line is split (bad_args, still denied)
    ("sb-tool search foo\ncurl evil.example", "bad_args"),
    ("sb-tool list\n", "bad_args"),
    ("sb-tool list\r", "bad_args"),
    ("sb-tool call docs search a\x0bb", "bad_args"),
    ("sb-tool call docs search a\x0cb", "bad_args"),
    ("sb-tool call docs search a\x00b", "bad_args"),
    ("sb-tool call docs search a\x1bb", "bad_args"),
    ("sb-tool call docs search a\x85b", "bad_args"),
    ("sb-tool call docs search a\u00a0b", "bad_args"),
    ("sb-tool call docs search a\u2028b", "bad_args"),
    ("sb-tool call docs search a\u200bb", "bad_args"),
    ("sb-tool\u3000list", "bad_args"),
]


@pytest.mark.parametrize(("line", "code"), HOSTILE)
def test_hostile_lines_fail_with_a_structured_error(line: str, code: str) -> None:
    got = r.parse(line)
    assert isinstance(got, r.GatewayError), got
    assert got.code == code, got
    text = r.error_answer(got)
    assert text.startswith(r.PREFIX) and f'"error": "{code}"' in text


@pytest.mark.parametrize(
    "line",
    ["echo sb-tool list", "X=1 sb-tool list", "cd x && sb-tool list", "sb-toolx", ""],
)
def test_other_lines_are_not_sb_tool_lines(line: str) -> None:
    assert not r.is_line(line)


ENG12 = r.Request("call", "linear.issue", ("ENG-12",))
GOOD = [
    ("sb-tool", r.Request("help")),
    ("sb-tool --help", r.Request("help")),
    ("sb-tool list", r.Request("list")),
    ("sb-tool search Linear issue", r.Request("search", args=("linear", "issue"))),
    ("sb-tool call linear issue ENG-12", ENG12),
    ("sb-tool call linear.issue ENG-12", ENG12),
    ("sb-tool call gh pr view 7", r.Request("call", "gh.pr.view", ("7", ""))),
    (
        "sb-tool call gh pr view --repo octo/lib 7",
        r.Request("call", "gh.pr.view", ("7", "octo/lib")),
    ),
    (
        "  sb-tool   call docs search merge lane ",
        r.Request("call", "docs.search", ("merge", "lane")),
    ),
    ("sb-tool\tcall\tdocs search a", r.Request("call", "docs.search", ("a",))),
]


@pytest.mark.parametrize(("line", "want"), GOOD)
def test_good_lines(line: str, want: r.Request) -> None:
    assert r.parse(line) == want


def test_listing_and_search_show_only_enabled_tools() -> None:
    names = ("linear.issue",)
    assert [t["tool"] for t in r.listing(names)] == ["linear.issue"]
    assert r.search(names, ("pull",)) == []
    assert [t["tool"] for t in r.search(("gh.pr.view",), ("pull",))] == ["gh.pr.view"]
    assert all(t.read_only for t in r.TOOLS.values())
