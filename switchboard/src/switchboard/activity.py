"""One-line, bounded, secret-free summaries of agent tool calls.

Stored in `run.tool` / `orchestrator.tool` events and streamed to the
dashboard, so a summary never contains file contents, edit text or anything
that looks like a credential. Redaction is best effort; the inputs that carry
content (Write, Edit, MCP tool arguments) are reduced to a path or to argument
names instead.
"""

import re
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

SUMMARY_MAX = 200
REDACTED = "***"
# workspace Task 0: redact never runs its patterns on more than this many
# UTF-8 bytes; the rest is dropped (see redact).
REDACT_CAP = 256 * 1024
_CUT_BACK = 64 * 1024  # how far back a cut looks for a newline
# end workspace Task 0

# Orchestrator arguments typed by the user: recorded as a size only.
_FREE_TEXT = frozenset({"body", "text"})

# Which input field summarizes each built-in tool (never a content field).
_FIELD = {
    "Bash": "command",
    "Read": "file_path",
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
    "Glob": "pattern",
    "WebFetch": "url",
    "WebSearch": "query",
    "Task": "description",
    "Agent": "description",
    "Skill": "skill",
}


# workspace Task 0
class _Linear:
    """A regex stand-in (finditer, sub, pattern) for a pattern whose plain
    regex form backtracks super-linearly. `scan(text)` yields the matches the
    old regex's finditer would, reading each character a bounded number of
    times."""

    def __init__(
        self, pattern: str, scan: Callable[[str], Iterator[re.Match[str]]]
    ) -> None:
        self.pattern = pattern
        self._scan = scan

    def finditer(self, text: str) -> Iterator[re.Match[str]]:
        return self._scan(text)

    def sub(self, repl: str | Callable[[re.Match[str]], str], text: str) -> str:
        out, at = [], 0
        for m in self._scan(text):
            out += (text[at : m.start()], repl if isinstance(repl, str) else repl(m))
            at = m.end()
        out.append(text[at:])
        return "".join(out)


_Find = Callable[[str, int], re.Match[str] | None]


def _leftmost(find: _Find) -> Callable[[str], Iterator[re.Match[str]]]:
    """finditer from `find(text, pos)`, the leftmost match at or after pos."""

    def scan(text: str) -> Iterator[re.Match[str]]:
        pos = 0
        while (m := find(text, pos)) is not None:
            yield m
            pos = m.end()

    return scan


class _Next:
    """`find(text, pos)` for increasing `pos`, remembering the last answer:
    the leftmost match at or after a smaller pos is still the leftmost one
    when it starts at or after the new pos, so nothing is read twice."""

    def __init__(self, find: _Find, text: str) -> None:
        self._find, self._text = find, text
        self._m: re.Match[str] | None = None
        self._done = False

    def __call__(self, pos: int) -> re.Match[str] | None:
        if not self._done and (self._m is None or self._m.start() < pos):
            self._m = self._find(self._text, pos)
            self._done = self._m is None
        return self._m


_WORD_BOUNDARY = re.compile(r"\b")

# user:password@ in URLs: the old `\b[a-z][a-z0-9+.-]*://` restarted at
# every word boundary inside a long scheme-like run. A match starts at the
# first `\b[a-z]` of a whole run that ends in `://`, so each run is read once.
_URL_SCHEME_RUN = re.compile(r"(?i)(?<![a-z0-9+.-])[a-z0-9+.-]++://")
_URL_SCHEME_START = re.compile(r"(?i)\b[a-z]")
_URL_AUTH = re.compile(r"(?i)([a-z][a-z0-9+.-]*+://[^/\s:@]++:)([^/\s@]++)(@)")


def _find_url_auth(text: str, pos: int) -> re.Match[str] | None:
    while (run := _URL_SCHEME_RUN.search(text, pos)) is not None:
        scheme_end = run.end() - 3
        start = _URL_SCHEME_START.search(text, run.start(), scheme_end)
        if start is not None:
            m = _URL_AUTH.match(text, start.start())
            if m is not None:
                return m
        pos = scheme_end
    return None


# NAME=value / NAME: value where NAME mentions a secret (or ends in _KEY).
# NAME is the rest of a `[A-Z0-9_.-]` run from its first word boundary (the
# run is followed by `\s*[=:]`, so it can't end sooner); the secret word is
# looked up in it afterwards, instead of by backtracking around it.
_SECRET_WORD = re.compile(
    r"(?i)(?:TOKEN|SECRET|PASS|PWD|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|"
    r"CREDENTIALS?|AUTH|_KEY)"
)
_NAME_RUN = re.compile(r"(?i)(?<![A-Z0-9_.-])[A-Z0-9_.-]++(?=\s*+[=:])")
_NAME_VALUE = re.compile(r"(?i)([A-Z0-9_.-]++\s*+[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)")


def _find_name_value(text: str, pos: int) -> re.Match[str] | None:
    while (run := _NAME_RUN.search(text, pos)) is not None:
        end = run.end()
        start = _WORD_BOUNDARY.search(text, run.start(), end)
        if (
            start is not None
            and start.start() < end
            and _SECRET_WORD.search(text, start.start(), end) is not None
            and (m := _NAME_VALUE.match(text, start.start())) is not None
        ):
            return m
        pos = end
    return None


# "some-key-or-token-name": value. The old regex backtracked over every
# secret word in an unclosed key. A key runs from a `"` to the next `"` on
# its line, so each `"` is tried once and its word is looked up afterwards.
_JSON_KEY_WORD = re.compile(r"(?i)(?:key|token|secret|pass|auth)")
_JSON_KEY_BODY = re.compile(r"[^\"\n]*+")
_JSON_KEY_VALUE = re.compile(r"(?i)(\"[^\"\n]*+\"\s*+:\s*)(\"[^\"\n]*\"|[^\s,}\]]+)")


def _find_json_key(text: str, pos: int) -> re.Match[str] | None:
    while (start := text.find('"', pos)) >= 0:
        end = _JSON_KEY_BODY.match(text, start + 1).end()
        if (
            text.startswith('"', end)
            and _JSON_KEY_WORD.search(text, start + 1, end) is not None
            and (m := _JSON_KEY_VALUE.match(text, start)) is not None
        ):
            return m
        pos = start + 1
    return None


# `mysql ... -p SECRET`: the old regex scanned to the end of the line from
# every tool name on it. A tool name matches when the first ` -p` that has a
# value after it comes no later than the first `;&|` or newline; both are
# looked up once for the whole text (_Next), then the match is built.
_PASSWORD_TOOL = (
    r"\b(?:mysql|mysqldump|mysqladmin|mariadb|docker|podman|sshpass|mongosh?)\b"
)
_PASSWORD_TOOL_NAME = re.compile(_PASSWORD_TOOL)
_PASSWORD_FLAG_AT = re.compile(r"\s-p(?=\S|\s\S)")
_PASSWORD_STOP = re.compile(r"[;&|\n]")
_PASSWORD_ARGS = re.compile("(" + _PASSWORD_TOOL + r"[^;&|\n]*?\s-p\s?)(\S+)")


def _scan_password_flags(text: str) -> Iterator[re.Match[str]]:
    flag, stop = (
        _Next(_PASSWORD_FLAG_AT.search, text),
        _Next(_PASSWORD_STOP.search, text),
    )
    pos = 0
    while (tool := _PASSWORD_TOOL_NAME.search(text, pos)) is not None:
        pos = tool.end()
        at, end = flag(pos), stop(pos)
        if at is None or (end is not None and end.start() < at.start()):
            continue
        m = _PASSWORD_ARGS.match(text, tool.start())
        if m is not None:
            yield m
            pos = m.end()


# Token shapes. A JWT (`eyJ` + three dotted parts) is looked up apart: in a
# long `[A-Za-z0-9_-]` run every `eyJ` after a `-` restarted the old regex,
# which read the run to its end each time. A JWT that fails at one `eyJ`
# fails at every later `eyJ` of the same run, so the run is skipped.
_TOKEN_SHAPES = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"sk-[A-Za-z0-9_-]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|"
    r"glpat-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{10,}|[sr]k_(?:live|test)_[A-Za-z0-9]{8,}|"
    r"AIza[0-9A-Za-z_-]{16,}|xapp-[A-Za-z0-9-]{10,})"
)
_JWT_START = re.compile(r"\beyJ")
_JWT = re.compile(r"eyJ[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]{10,}+\.[A-Za-z0-9_-]++")
_JWT_RUN = re.compile(r"[A-Za-z0-9_-]*+")


def _find_jwt(text: str, pos: int) -> re.Match[str] | None:
    while (start := _JWT_START.search(text, pos)) is not None:
        if (m := _JWT.match(text, start.start())) is not None:
            return m
        pos = _JWT_RUN.match(text, start.end()).end()
    return None


def _scan_tokens(text: str) -> Iterator[re.Match[str]]:
    # The old regex tried the JWT shape last, so the others win a tie.
    shape, jwt = _Next(_TOKEN_SHAPES.search, text), _Next(_find_jwt, text)
    pos = 0
    while True:
        a, b = shape(pos), jwt(pos)
        m = b if b is not None and (a is None or b.start() < a.start()) else a
        if m is None:
            return
        yield m
        pos = m.end()


# end workspace Task 0

# Applied in order; each keeps group 1 (and group 3) and hides group 2.
_SECRETS = (
    # Authorization header values
    re.compile(r"(?i)(\b(?:bearer|basic|token)\s+)([A-Za-z0-9._~+/=-]{8,})"),
    # user:password@ in URLs (workspace Task 0: linear, see _find_url_auth)
    _Linear(_URL_AUTH.pattern, _leftmost(_find_url_auth)),
    # NAME=value / NAME: value where NAME mentions a secret (or ends in _KEY)
    # (workspace Task 0: linear, see _find_name_value)
    _Linear(_SECRET_WORD.pattern, _leftmost(_find_name_value)),
    # "some-key-or-token-name": "value" (JSON bodies and headers)
    # (workspace Task 0: linear, see _find_json_key)
    _Linear(_JSON_KEY_WORD.pattern, _leftmost(_find_json_key)),
    # Cookie / Set-Cookie header values (up to the closing quote or line end)
    re.compile(r"(?i)(\b(?:set-)?cookie\s*:\s*)([^\"'\n]+)"),
    # curl -u user:pass, -uuser:pass, --user user:pass, --user=user:pass
    re.compile(r"(?i)((?:^|\s)(?:-u|--user)(?:=|\s*))([^\s:]*:\S+)"),
    # `-p` is a password flag for these tools (-pSECRET or -p SECRET); this
    # over-redacts `docker run -p 80:80`, which is the safe side. Elsewhere
    # `-p` (mkdir -p, git add -p, psql -p PORT) is left alone.
    # (workspace Task 0: linear, see _scan_password_flags)
    _Linear(_PASSWORD_ARGS.pattern, _scan_password_flags),
    # aws configure set <name> <value>: any value
    re.compile(r"(?i)(\baws\s+configure\s+set\s+\S+\s+)(\S+)"),
    # --password value, --token=value
    re.compile(
        r"(?i)(--?(?:token|password|passwd|secret|api-key|apikey|auth)[= ]\s*)"
        r"(\"[^\"]*\"|'[^']*'|\S+)"
    ),
    # M4L Task 1: Linear personal API keys and OAuth tokens, wherever they
    # appear (group 1 is empty, so the whole token is hidden).
    re.compile(r"()(lin_(?:api|oauth)_[A-Za-z0-9]{8,})"),
    # end M4L Task 1
)
# Well-known token shapes, replaced whole (workspace Task 0: linear, see
# _scan_tokens).
_TOKENS = _Linear(_TOKEN_SHAPES.pattern + "|" + _JWT.pattern, _scan_tokens)


_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
)


def _hide(match: re.Match[str]) -> str:
    tail = match.group(3) if match.re.groups >= 3 else ""
    return match.group(1) + REDACTED + tail


# workspace Task 0
_WHITESPACE = re.compile(r"\s")
_CLOSE_QUOTES = "\"'"


def redact(text: str) -> str:
    """`text` with credentials hidden. Past REDACT_CAP UTF-8 bytes it is cut
    first: back to a newline in the last 64 KiB, or else before the trailing
    run of non-whitespace (the front of a cut token). A quoted value the cut
    lands in is hidden whole. Only a marker with the dropped size is added;
    the dropped text is never returned."""
    if len(text) * 4 <= REDACT_CAP:  # cheap: no character is over 4 bytes
        return _redact(text)
    data = text.encode("utf-8", "surrogatepass")
    if len(data) <= REDACT_CAP:
        return _redact(text)
    cut = REDACT_CAP
    while data[cut] & 0xC0 == 0x80:  # a continuation byte: mid-character
        cut -= 1
    newline = data.rfind(b"\n", cut - _CUT_BACK, cut)
    if newline >= 0:
        kept = data[:newline].decode("utf-8", "surrogatepass")
    else:
        head = data[:cut].decode("utf-8", "surrogatepass")
        space = _WHITESPACE.search(head[::-1])
        kept = head[: len(head) - space.end()] if space is not None else ""
    dropped = len(data) - len(kept.encode("utf-8", "surrogatepass"))
    # Fail closed: a quoted value cut in half has lost its closing quote, so
    # it would be hidden only up to its first space. Closing quotes appended
    # for the patterns close it, so all of it is hidden; whatever is left of
    # them (all, the `'` alone, or nothing) is taken off again.
    out = _redact(kept + _CLOSE_QUOTES)
    if out.endswith(_CLOSE_QUOTES):
        out = out[:-2]
    elif out.endswith("'"):  # the `"` closed a value, which ends in ***
        out = out[:-1]
    return out + (
        f"\n[switchboard: {dropped} bytes past the 256 KB redaction limit "
        "were not kept]"
    )


# end workspace Task 0


def _redact(text: str) -> str:
    text = _PRIVATE_KEY.sub(REDACTED, text)
    text = _TOKENS.sub(REDACTED, text)
    for pattern in _SECRETS:
        text = pattern.sub(_hide, text)
    return text


def one_line(text: str, limit: int = SUMMARY_MAX) -> str:
    """Collapse whitespace and cut to `limit` characters (ending with "…")."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1] + "…"


def _first_command_line(command: str) -> str:
    """Only the first line, cut before a heredoc/here-string marker: later
    lines and heredoc bodies are file content, never summarized."""
    lines = command.strip().splitlines()
    return lines[0].split("<<")[0] if lines else ""


def _bare_url(url: str) -> str:
    """Scheme, host and path only: no user:pass@, query string or fragment."""
    try:
        parts = urlsplit(url.strip())
        if not parts.netloc:
            return re.split(r"[?#]", url.strip())[0]
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}{parts.path}"
    except ValueError:
        return ""


def summarize_tool(name: str, tool_input: Any) -> str:
    """What a tool call is about, for the activity feed."""
    if not isinstance(tool_input, dict):
        return ""
    if name == "Grep":
        pattern, path = tool_input.get("pattern"), tool_input.get("path")
        text = str(pattern) if isinstance(pattern, str) else ""
        if isinstance(path, str) and path:
            text = f"{text} in {path}"
    elif name == "TodoWrite":
        todos = tool_input.get("todos")
        text = f"{len(todos)} todos" if isinstance(todos, list) else ""
    elif name == "AskUserQuestion":
        questions = tool_input.get("questions")
        text = f"{len(questions)} question(s)" if isinstance(questions, list) else ""
    elif (field := _FIELD.get(name)) is not None:
        value = tool_input.get(field)
        text = value if isinstance(value, str) else ""
        if name == "Bash":
            text = _first_command_line(text)
        elif name == "WebFetch":
            text = _bare_url(text)
    else:
        # MCP and unknown tools: argument names only, never their values.
        text = ", ".join(sorted(str(k) for k in tool_input)[:10])
    return one_line(redact(text))


def summarize_args(args: Any) -> str:
    """Orchestrator tool arguments: short string values, redacted."""
    if not isinstance(args, dict):
        return ""
    parts = []
    for key in sorted(args):
        value = args[key]
        if key in _FREE_TEXT and isinstance(value, str):
            parts.append(f"{key}={len(value)} chars")  # never the content
        elif isinstance(value, str):
            parts.append(f"{key}={one_line(value, 60)}")
        elif isinstance(value, bool | int):
            parts.append(f"{key}={value}")
        elif isinstance(value, list):
            parts.append(f"{key}=[{len(value)}]")
    return one_line(redact(" ".join(parts)))
