"""Shared shell tokenizing and command-splitting primitives.

INFRA-558 correction 1b6bfb08 packet 2: :mod:`hermes_orchestrator.
checkout_guard` and the Ponytail guard each defined their own,
byte-identical ``_shell_tokens``/``_strip_redirections``. This module
is the one definition both import -- the Ponytail guard under its
existing private names, so its own (heavily corrected) behavior is
untouched byte-for-byte.

The pre-submission critique of that correction (S1-S3) found the
checkout guard still walking its own second representation of the
Ponytail command splitter -- a fixed separator set that missed glued
runs (``;\\n``, ``&&\\n``), pipes and subshell parens, and that read
heredoc bodies as commands. So the Ponytail gate's logical-line
scanner (:func:`scan`: quote-aware line splitting, ``$(...)``/backquote
extraction, heredoc bodies kept as data) and its operator rule
(:func:`operator_token`: ANY punctuation run is a boundary) moved here
verbatim, under public names; the Ponytail guard imports them back
under its old private names, so every one of its call sites is
unchanged. :func:`command_segments` is the checkout guard's walk over
them.
"""

from __future__ import annotations

import shlex

#: Redirection operators, whose OPERAND is a file name -- data, never a
#: command word.
REDIRECTS = frozenset({">", ">>", "<", ">&", "&>", "<&"})

#: How deep :func:`command_segments` follows nested command
#: substitutions before giving up on the rest (``None``: allow).
_MAX_SUBSTITUTION_DEPTH = 16


def shell_tokens(text: str) -> list[str] | None:
    """Tokenize ``text`` with a punctuation-aware :func:`shlex.shlex` so
    ``&&``/``||``/``;``/``|``/``2>&1`` are always their own tokens,
    never glued onto an adjacent word (plain :func:`shlex.split` would
    leave ``"hi;"`` as one token for ``"echo hi; git ..."``). ``None``
    on anything unparseable -- callers allow rather than guess.

    Always called on ONE logical line (see :func:`scan`): a newline is
    ordinary whitespace here.
    """

    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    # '#' must not hide trailing shell text from the recognizer.
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def strip_redirections(tokens: list[str]) -> list[str]:
    """The tokens with every redirection removed, operand included.

    A redirection names a FILE, never a command: without this, a
    positional-argument walk over ``mkdir -p out 2>/dev/null`` or
    ``git clone url dest > log`` misreads the redirect target as a
    positional path. The file descriptor in front of the operator
    (``2> log``, ``2>&1``) is a separate token in ``shlex``'s
    punctuation mode, so it is dropped with it.
    """

    kept: list[str] = []
    index = 0
    size = len(tokens)
    while index < size:
        token = tokens[index]
        if token in REDIRECTS:
            if kept and kept[-1].isdigit():
                kept.pop()  # the file descriptor of `2> log` / `2>&1`
            index += 2  # the operator and its target are data
            continue
        kept.append(token)
        index += 1
    return kept


# -- moved verbatim from codex_ponytail_guard (critique S1-S3) -----------

#: One opaque stand-in for a command substitution or backquote removed
#: from the text before tokenizing. It carries no ``$`` on purpose: the
#: proof checks for it by name wherever an unexpanded value blocks, so
#: the two cases stay distinguishable in the reasons.
SUBSTITUTION_MARK = "@@hermes-substitution@@"

#: A brace group's delimiters (INFRA-468), matched as EXACT tokens --
#: see :func:`operator_token`.
BRACE_GROUP = frozenset({"{", "}"})
PUNCTUATION = frozenset("();<>|&")


def operator_token(token: str) -> bool:
    """Whether TOKEN is a shell operator/punctuation run the recognizer
    treats as a segment boundary rather than a word -- every run of
    :data:`PUNCTUATION` characters (``&&``, ``|``, ``2>&1``, ...), plus
    a bare :data:`BRACE_GROUP` delimiter matched EXACTLY (INFRA-468),
    never a longer token that merely contains ``{``/``}`` such as
    `xargs`'s ``{}`` placeholder or a glued ``-I{}``."""

    return token in BRACE_GROUP or bool(
        token and all(char in PUNCTUATION for char in token)
    )


def closing_paren(text: str, index: int) -> int | None:
    """The index of the ``)`` closing a ``$(`` opened before ``index``."""

    depth = 1
    quote: str | None = None
    while index < len(text):
        char = text[index]
        if quote == "'":
            if char == "'":
                quote = None
        elif char == "\\":
            index += 1
        elif quote == '"':
            if char == '"':
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def closing_backquote(text: str, index: int) -> int | None:
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == "`":
            return index
        index += 1
    return None


def heredoc_delimiter(text: str, index: int) -> tuple[str | None, int]:
    """The delimiter word of a heredoc, and the index after it.

    ``None`` when the word cannot be read literally -- an unexpanded
    variable or substitution, an unbalanced quote, or no word at all.
    The body's end is then unknowable, so the caller must NOT consume
    anything as data (critique F5): it leaves the ``<<`` operator in the
    line, which fails closed exactly as it did before.
    """

    size = len(text)
    while index < size and text[index] in " \t":
        index += 1
    word: list[str] = []
    quote: str | None = None
    while index < size:
        char = text[index]
        if quote is not None:
            if char == quote:
                quote = None
            else:
                word.append(char)
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "\\" and index + 1 < size:
            word.append(text[index + 1])
            index += 2
            continue
        if char.isspace() or char in PUNCTUATION:
            break
        word.append(char)
        index += 1
    if quote is not None or not word:
        return None, index
    delimiter = "".join(word)
    if "$" in delimiter or SUBSTITUTION_MARK in delimiter:
        return None, index
    return delimiter, index


def consume_heredoc_bodies(
    text: str,
    index: int,
    pending: list[tuple[str, bool, bool]],
    bodies: list[tuple[bool, str]],
) -> int:
    """Drop the pending heredoc bodies from the text, keeping them as data.

    Each body runs from ``index`` to the line that is exactly its
    delimiter (leading tabs stripped for ``<<-``), or to the end of the
    text when the delimiter never appears -- which is what a shell does
    too, so nothing after it is a command either. Returns the index of
    the first character that is a command again.
    """

    size = len(text)
    for delimiter, strip_tabs, quoted in pending:
        collected: list[str] = []
        while index < size:
            end = text.find("\n", index)
            line = text[index:] if end < 0 else text[index:end]
            index = size if end < 0 else end + 1
            candidate = line.rstrip("\r")
            if strip_tabs:
                candidate = candidate.lstrip("\t")
            if candidate == delimiter:
                break
            collected.append(line)
        bodies.append((quoted, "\n".join(collected)))
    return index


def scan(
    text: str,
) -> tuple[list[str], list[tuple[str, str]], list[tuple[bool, str]], str | None]:
    """Split the input into logical lines, substitutions and heredoc data.

    Quote-aware, because that is the whole point (correction 7aab5ce7
    packet 3): a newline or a ``$(`` inside a single-quoted argument is
    DATA, while ``$(`` inside double quotes really does open a command
    context. A heredoc body is data too, and the delimiter token that
    ends it is right here in the text (critique F5), so it is consumed
    and returned as ``(delimiter was quoted, body)`` instead of leaving
    the whole input unprovable.

    Returns the lines with every substitution replaced by
    :data:`SUBSTITUTION_MARK` and every heredoc removed, the
    ``(kind, inner text)`` of each substitution for separate analysis,
    the heredoc bodies, and a problem string when the text is
    structurally unbalanced.
    """

    lines: list[str] = []
    current: list[str] = []
    substitutions: list[tuple[str, str]] = []
    heredocs: list[tuple[bool, str]] = []
    pending: list[tuple[str, bool, bool]] = []
    quote: str | None = None
    index = 0
    size = len(text)
    while index < size:
        char = text[index]
        if quote == "'":
            if char == "'":
                quote = None
            current.append(char)
            index += 1
            continue
        if char == "\\":
            following = text[index + 1] if index + 1 < size else ""
            if quote is None and following in ("\n", "\r"):
                # A continued line is ONE logical command line.
                index += 2
                if following == "\r" and index < size and text[index] == "\n":
                    index += 1
                current.append(" ")
                continue
            current.append(char)
            if following:
                current.append(following)
                index += 2
            else:
                index += 1
            continue
        if char == "'" and quote is None:
            quote = "'"
            current.append(char)
            index += 1
            continue
        if char == '"':
            quote = None if quote == '"' else '"'
            current.append(char)
            index += 1
            continue
        if char == "`":
            end = closing_backquote(text, index + 1)
            if end is None:
                return [], [], [], "an unbalanced backquote cannot be proven safe"
            substitutions.append(
                ("backquote command substitution", text[index + 1 : end])
            )
            current.append(SUBSTITUTION_MARK)
            index = end + 1
            continue
        if char == "$" and index + 1 < size and text[index + 1] == "(":
            end = closing_paren(text, index + 2)
            if end is None:
                return (
                    [],
                    [],
                    [],
                    "an unbalanced command substitution cannot be proven safe",
                )
            substitutions.append(
                ("command substitution", text[index + 2 : end])
            )
            current.append(SUBSTITUTION_MARK)
            index = end + 1
            continue
        if quote is None and char == "<" and text.startswith("<<", index):
            after = index + 2
            if after < size and text[after] == "<":
                # A here-STRING: its operand is one word on THIS line,
                # not a body on the following ones. Unmodeled, exactly
                # as before.
                current.append("<<<")
                index = after + 1
                continue
            strip_tabs = after < size and text[after] == "-"
            if strip_tabs:
                after += 1
            quoted = after < size and text[after] in "'\"\\"
            delimiter, after = heredoc_delimiter(text, after)
            if delimiter is None:
                # No provable delimiter: leave the operator in the line
                # so the unmodeled-operator block still fails closed.
                current.append("<<")
                index += 2
                continue
            pending.append((delimiter, strip_tabs, quoted))
            index = after
            continue
        if quote is None and char in "\n\r":
            lines.append("".join(current))
            current = []
            index += 1
            if pending:
                index = consume_heredoc_bodies(text, index, pending, heredocs)
                pending = []
            continue
        current.append(char)
        index += 1
    lines.append("".join(current))
    return lines, substitutions, heredocs, None



# -- the checkout guard's walk over the shared primitives --------------


def split_segments(tokens: list[str]) -> list[list[str]]:
    """One tokenized logical line split into simple commands.

    Redirections are removed first (:func:`strip_redirections`), then
    EVERY remaining operator token (:func:`operator_token` -- ``;``,
    ``&&``, ``||``, ``|``, ``&``, ``(``, ``)``, ``{``, ``}`` and any
    glued run of them such as ``;;`` or ``|&``) closes the current
    segment. Empty segments are dropped.
    """

    segments: list[list[str]] = []
    current: list[str] = []
    for token in strip_redirections(tokens):
        if operator_token(token):
            if current:
                segments.append(current)
            current = []
            continue
        current.append(token)
    if current:
        segments.append(current)
    return segments


def command_segments(text: str, *, _depth: int = 0) -> list[list[str]] | None:
    """Every simple command in ``text``, in order, as word lists.

    :func:`scan` splits the text into logical lines (quote-aware, so a
    newline inside quotes stays data, and a run like ``;\\n`` or
    ``&&\\n`` ends the line wherever the newline sits), lifts each
    ``$(...)``/backquote substitution out for separate analysis, and
    drops heredoc bodies as data. Each line is tokenized and split by
    :func:`split_segments`; the substitutions' own commands follow the
    line commands. A line that cannot be tokenized contributes nothing.
    ``None`` when the text is structurally unbalanced (an unclosed
    ``$(`` or backquote) or nested past :data:`_MAX_SUBSTITUTION_DEPTH`
    -- the caller decides what an unreadable command means.
    """

    if _depth > _MAX_SUBSTITUTION_DEPTH:
        return None
    lines, substitutions, _heredocs, problem = scan(text)
    if problem is not None:
        return None
    segments: list[list[str]] = []
    for line in lines:
        tokens = shell_tokens(line)
        if tokens:
            segments.extend(split_segments(tokens))
    for _kind, inner in substitutions:
        nested = command_segments(inner, _depth=_depth + 1)
        if nested is None:
            return None
        segments.extend(nested)
    return segments
