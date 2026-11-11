"""Plain-language hygiene for a PR body (016 salvage, from Harness
`plain_text.hygiene`, INFRA-623). Pure: no IO.

A composed task's PR is read by people who have never seen Switchboard or
its Linear board. `hygiene` rewrites internal phrasing into plain language
and glosses the first bare ticket id and task id; it is idempotent
(`hygiene(hygiene(x)) == hygiene(x)`). Fenced code blocks (an unterminated
one runs to the end), inline code, URLs and `path:line` references are lifted
out first and restored byte for byte, so nothing a reader copies or clicks
changes.
"""

import re

_PROTECTED = re.compile(
    r"```.*?```"
    r"|~~~.*?~~~"
    r"|`[^`\n]+`"
    r"|https?://[^\s<>)\]]+"
    r"|(?:[\w.\-]+/)*[\w.\-]+\.[A-Za-z0-9]+:\d+(?:[-:]\d+)?",
    re.DOTALL,
)
_UNTERMINATED_FENCE = re.compile(r"(?:```|~~~).*\Z", re.DOTALL)
_HOLE = "\x00{}\x00"
_HOLE_PATTERN = re.compile("\x00(\\d+)\x00")

_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"\bas\s+(?:noted|stated|recorded|said)\s+in\s+Linear\b", re.I),
        "as recorded in the project tracker",
    ),
    (re.compile(r"\bper\s+Linear\b", re.I), "per the project tracker"),
    (re.compile(r"\bin\s+this\s+thread\b", re.I), "in this discussion"),
    (re.compile(r"\bthis\s+thread\b", re.I), "this discussion"),
)

_TEAM_KEY = r"(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,10}"
_TICKET_ID = rf"\b({_TEAM_KEY}-\d+)\b"
_TASK_ID = r"\b(t_[0-9a-f]{12})\b"
# Hyphenated tokens that look like a ticket id but are standards names.
_NOT_TICKETS = frozenset(
    {"UTF", "SHA", "ISO", "HTTP", "TLS", "RFC", "CVE", "PEP", "MD", "AES",
     "RSA", "TCP", "UDP", "IPV", "SSL", "EN", "US", "UN", "GPT", "COVID"}
)  # fmt: skip
_TICKET_GLOSS = "an internal work item"
_TASK_GLOSS = "a Switchboard task"


def hygiene(text: str) -> str:
    """`text` with internal phrasing in plain language, the first mention of
    each bare ticket id and task id glossed."""
    holes: list[str] = []

    def lift(match: re.Match[str]) -> str:
        holes.append(match.group(0))
        return _HOLE.format(len(holes) - 1)

    lifted = _UNTERMINATED_FENCE.sub(lift, _PROTECTED.sub(lift, text))
    for pattern, plain in _PHRASES:
        lifted = pattern.sub(
            lambda m, p=plain: p[0].upper() + p[1:] if m.group(0)[0].isupper() else p,
            lifted,
        )
    lifted = _gloss(lifted, _TICKET_ID, _TICKET_GLOSS)
    lifted = _gloss(lifted, _TASK_ID, _TASK_GLOSS)
    return _HOLE_PATTERN.sub(lambda m: holes[int(m.group(1))], lifted)


def _gloss(text: str, ident: str, gloss: str) -> str:
    """The first bare mention of each id gets `(gloss)`; an id followed by a
    parenthesis (glossed by an earlier pass, or by the writer) is not."""
    seen = set(re.findall(rf"{ident} \(", text))

    def one(match: re.Match[str]) -> str:
        found = match.group(1)
        if found in seen or found.split("-")[0] in _NOT_TICKETS:
            return found
        seen.add(found)
        return f"{found} ({gloss})"

    return re.sub(rf"{ident}(?!\s*\()", one, text)
