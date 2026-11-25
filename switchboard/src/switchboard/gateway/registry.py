"""The tool registry and the `sb-tool` line parser (012, spec D5-D7).

Pure: no I/O, no switchboard imports beyond the regexes it shares, so the
policy module and the config validator can import it.

`parse(command)` reads one Bash command line that starts with `sb-tool` and
returns a `Request` or a `GatewayError`. First, any control character or
any whitespace other than a space or a tab (a newline, a carriage return,
U+2028, a no-break space, a zero-width space) fails the whole line with
`bad_args`, before it is split into words. Then the line is argv only (F2):
every word must match `WORD` (letters, digits and `._/:@+-`); a quote, `$`,
`;`, `|`, `&`, `>`, a backtick, `=` or a glob fails it with `plain_args`.
Each tool then checks its own arguments against an allowlist. Nothing here
names a run: the caller's identity is the session's (F1). Whatever the
verdict, the line never runs: a refused line is still denied.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

PROGRAM = "sb-tool"
REGISTRY_VERSION = "012.1"
LINE_MAX = 1000
WORD = re.compile(r"^[A-Za-z0-9._/:@+-]{1,200}$")
# The Linear identifier (linear/client.IDENTIFIER_RE, repeated: a leaf module)
# 091 Task 7 fix: a team key may start with a digit (1ALL) but holds a letter
ISSUE_ID = re.compile(r"^(?=[A-Z0-9]*[A-Z])[A-Z0-9]{1,10}-\d{1,7}$")
# end 091 Task 7 fix
PR_NUMBER = re.compile(r"^[1-9]\d{0,6}$")
SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
SEARCH_WORD = re.compile(r"^[A-Za-z0-9._/:@+-]{1,40}$")
MAX_SEARCH_WORDS = 8
PREFIX = "sb-tool (Core ran this on the host; your shell did not): "
VERBS = ("list", "search", "call", "help")


@dataclass(frozen=True)
class Tool:
    name: str  # dotted: the config's and the audit's name
    words: tuple[str, ...]  # the same name as command words
    summary: str
    usage: str
    read_only: bool = True


TOOLS: dict[str, Tool] = {
    t.name: t
    for t in (
        Tool(
            "linear.issue",
            ("linear", "issue"),
            "Read one Linear issue: title, state, labels, description, comments.",
            "sb-tool call linear issue <ID>   (an identifier like ENG-123)",
        ),
        Tool(
            "gh.pr.view",
            ("gh", "pr", "view"),
            "Read one GitHub pull request: title, state, branches, body, files.",
            "sb-tool call gh pr view <number> [--repo owner/name]",
        ),
        Tool(
            "docs.search",
            ("docs", "search"),
            "Search the operator's docs folders for lines holding every word.",
            "sb-tool call docs search <word> [<word> ...]",
        ),
    )
}


@dataclass(frozen=True)
class GatewayError:
    code: str
    message: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Request:
    verb: str  # list | search | call | help
    tool: str | None = None  # a TOOLS name (call)
    args: tuple[str, ...] = ()  # the tool's validated arguments, or search words


def _err(code: str, message: str, **extra: Any) -> GatewayError:
    return GatewayError(code, message, extra)


def is_line(command: Any) -> bool:
    """Whether a Bash command is an sb-tool line (its first word is
    `sb-tool`). Such a line never runs: Core answers it (policy.SB_TOOL)."""
    if not isinstance(command, str):
        return False
    words = command.strip().split(maxsplit=1)
    return bool(words) and words[0] == PROGRAM


def resolve(words: tuple[str, ...]) -> tuple[Tool | None, tuple[str, ...]]:
    """The tool the leading words name (dotted, or as words: the longest
    match) and the words after it."""
    if not words:
        return None, ()
    if words[0] in TOOLS:
        return TOOLS[words[0]], words[1:]
    best: Tool | None = None
    for t in TOOLS.values():
        n = len(t.words)
        if words[:n] == t.words and (best is None or n > len(best.words)):
            best = t
    if best is None:
        return None, words
    return best, words[len(best.words) :]


def validate(tool: Tool, args: tuple[str, ...]) -> tuple[str, ...] | GatewayError:
    """The tool's arguments, normalised, or `bad_args`."""
    usage = {"usage": tool.usage}
    if tool.name == "linear.issue":
        if len(args) != 1 or not ISSUE_ID.fullmatch(args[0]):
            return _err(
                "bad_args", "linear.issue takes one issue id like ENG-123", **usage
            )
        return args
    if tool.name == "gh.pr.view":
        number, repo, rest = None, "", list(args)
        while rest:
            a = rest.pop(0)
            if a == "--repo" and rest and not repo:
                repo = rest.pop(0)
                if not SLUG.fullmatch(repo):
                    return _err("bad_args", "--repo takes owner/name", **usage)
            elif number is None and PR_NUMBER.fullmatch(a):
                number = a
            else:
                return _err(
                    "bad_args",
                    "gh.pr.view takes a PR number and optionally --repo owner/name",
                    **usage,
                )
        if number is None:
            return _err("bad_args", "gh.pr.view needs a PR number", **usage)
        return (number, repo)
    if tool.name == "docs.search":
        if (
            not args
            or len(args) > MAX_SEARCH_WORDS
            or not all(SEARCH_WORD.fullmatch(a) and not a.startswith("-") for a in args)
        ):
            return _err(
                "bad_args",
                f"docs.search takes 1 to {MAX_SEARCH_WORDS} plain words",
                **usage,
            )
        return args
    return _err("unknown_tool", f"no tool {tool.name}")  # a TOOLS entry without rules


def _odd_char(command: str) -> str | None:
    """The first control character, or whitespace other than space and tab,
    in `command` (str.split would split on it), else None."""
    for ch in command:
        if ch in " \t":
            continue
        if ch.isspace() or unicodedata.category(ch).startswith("C"):
            return ch
    return None


def parse(command: Any) -> Request | GatewayError:
    if not isinstance(command, str) or not is_line(command):
        return _err("usage", f"not an {PROGRAM} line")
    if (ch := _odd_char(command)) is not None:
        return _err(
            "bad_args",
            f"{PROGRAM} takes one line of words split by spaces: no newline or "
            f"other control or space character (U+{ord(ch):04X})",
        )
    if len(command) > LINE_MAX:
        return _err("plain_args", f"the line is over {LINE_MAX} characters")
    words = tuple(command.split())
    if not all(WORD.fullmatch(w) for w in words[1:]):
        return _err(
            "plain_args",
            f"{PROGRAM} takes plain words only: no quotes, pipes, redirection, "
            "variables, `=`, `;`, `&&` or globs; run it alone on its line",
        )
    rest = words[1:]
    if not rest or rest[0] in ("help", "--help", "-h"):
        return Request("help")
    verb, rest = rest[0], rest[1:]
    if verb == "list":
        if rest:
            return _err("bad_args", "list takes no arguments")
        return Request("list")
    if verb == "search":
        if not rest or len(rest) > MAX_SEARCH_WORDS:
            return _err("bad_args", f"search takes 1 to {MAX_SEARCH_WORDS} words")
        return Request("search", args=tuple(w.lower() for w in rest))
    if verb == "call":
        tool, args = resolve(rest)
        if tool is None:
            return _err(
                "unknown_tool",
                f"no tool {' '.join(rest[:3]) or '(none named)'}; see `{PROGRAM} list`",
            )
        got = validate(tool, args)
        if isinstance(got, GatewayError):
            return got
        return Request("call", tool.name, got)
    return _err("unknown_verb", f"{verb[:40]} is not a verb; one of {', '.join(VERBS)}")


# --- answers ----------------------------------------------------------------


def answer(payload: dict[str, Any]) -> str:
    """The one line the agent is told (spec D6)."""
    return PREFIX + json.dumps(payload, sort_keys=True)


def error_answer(err: GatewayError) -> str:
    return answer({"ok": False, "error": err.code, "message": err.message, **err.extra})


def usage() -> str:
    return (
        f"{PROGRAM} list | {PROGRAM} search <words> | {PROGRAM} call <tool> <args>. "
        "A call writes its result to a file under .switchboard/tools/ and prints "
        "the path; grep or Read it. Run it alone on its line."
    )


def listing(names: tuple[str, ...]) -> list[dict[str, str]]:
    return [
        {"tool": t.name, "summary": t.summary, "usage": t.usage}
        for t in (TOOLS[n] for n in names if n in TOOLS)
    ]


def search(names: tuple[str, ...], words: tuple[str, ...]) -> list[dict[str, str]]:
    """The enabled tools whose name or summary holds any of `words`."""
    out = []
    for item in listing(names):
        hay = f"{item['tool']} {item['summary']}".lower()
        if any(w in hay for w in words):
            out.append(item)
    return out
