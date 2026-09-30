"""Plain-language hygiene for text the harness writes for human readers.

INFRA-623: a pull request body or a comment on GitHub is read by product
people who have never seen a ruling register or a Linear board. This
module is one pure function, :func:`hygiene`, that rewrites internal
phrasing into plain language and glosses bare ticket and ruling IDs. It
does no I/O, holds no state, and is idempotent: ``hygiene(hygiene(x)) ==
hygiene(x)``.

Fenced code blocks, inline code, URLs and ``path:line`` references are
lifted out before any rewrite and restored byte-for-byte after, so a
reference a reader may need to copy or click is never altered.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

#: Spans that must never be rewritten. Order matters: fenced blocks
#: first, then inline code, then URLs, then ``path:line`` references.
_PROTECTED = re.compile(
    r"```.*?```"  # fenced code block (or an unterminated one to the end)
    r"|~~~.*?~~~"
    r"|`[^`\n]+`"  # inline code
    r"|https?://[^\s<>)\]]+"  # URL
    r"|(?:[\w.\-]+/)*[\w.\-]+\.[A-Za-z0-9]+:\d+(?:[-:]\d+)?",  # path:line
    re.DOTALL,
)
_UNTERMINATED_FENCE = re.compile(r"(?:```|~~~).*\Z", re.DOTALL)
_HOLE = "\x00{}\x00"
_HOLE_PATTERN = re.compile("\x00(\\d+)\x00")

_RULING_LEAD = re.compile(
    r"\b(?:per|under|as per|according to|see)\s+operator\s+ruling\s+#?\d+"
    r"\s*[,:;—-]\s*",
    re.IGNORECASE,
)
_RULING_BARE = re.compile(r"\boperator\s+ruling\s+#?\d+\b", re.IGNORECASE)
_RULING_ID = re.compile(r"\bruling\s+#?(\d+)\b(?!\s*\()", re.IGNORECASE)
_TEAM_KEY = r"(?=[A-Z0-9]*[A-Z])[A-Z0-9]{2,10}"
_TICKET_ID = re.compile(rf"\b({_TEAM_KEY}-\d+)\b(?!\s*\()")
_SENTENCE_START = re.compile(r"(?:\A|[.!?]\s+|\n\s*)\Z")

#: Fixed internal phrasings and their plain replacements.
_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bas\s+(?:noted|stated|recorded|said)\s+in\s+Linear\b", re.I),
     "as recorded in the project tracker"),
    (re.compile(r"\bper\s+Linear\b", re.I), "per the project tracker"),
    (re.compile(r"\bthe\s+Coordinator\s+said\b", re.I), "the project lead said"),
    (re.compile(r"\bthe\s+operator\s+said\b", re.I), "the product owner said"),
    (re.compile(r"\bin\s+this\s+thread\b", re.I), "in this discussion"),
    (re.compile(r"\bthis\s+thread\b", re.I), "this discussion"),
)

#: Hyphenated tokens that look like a ticket id but are standards names.
_NOT_TICKETS = frozenset(
    {"UTF", "SHA", "ISO", "HTTP", "TLS", "RFC", "CVE", "PEP", "MD", "AES",
     "RSA", "TCP", "UDP", "IPV", "SSL", "EN", "US", "UN", "GPT", "COVID"}
)
_TICKET_GLOSS = "an internal work item"
_RULING_GLOSS = "a standing platform rule"


def hygiene(text: str, *, glossary: Mapping[str, str] | None = None) -> str:
    """Return ``text`` with internal phrasing rewritten in plain language.

    ``glossary`` optionally maps a ticket id to its plain-English title,
    used as the gloss instead of the generic one.
    """

    holes: list[str] = []

    def lift(match: re.Match[str]) -> str:
        holes.append(match.group(0))
        return _HOLE.format(len(holes) - 1)

    lifted = _PROTECTED.sub(lift, text)
    # An unterminated fence protects everything after it.
    lifted = _UNTERMINATED_FENCE.sub(lift, lifted)

    def rewrite_lead(match: re.Match[str]) -> str:
        if _SENTENCE_START.search(match.string[: match.start()]):
            return "Platform rule: "
        return "under a platform rule, "

    lifted = _RULING_LEAD.sub(rewrite_lead, lifted)
    lifted = _RULING_BARE.sub("a platform rule", lifted)
    for pattern, replacement in _PHRASES:
        lifted = pattern.sub(
            lambda m, r=replacement: r[0].upper() + r[1:]
            if m.group(0)[0].isupper()
            else r,
            lifted,
        )

    glossed_rulings = set(
        re.findall(rf"\bruling\s+#?(\d+) \({_RULING_GLOSS}\)", lifted, re.I)
    )

    def gloss_ruling(match: re.Match[str]) -> str:
        number = match.group(1)
        if number in glossed_rulings:
            return match.group(0)
        glossed_rulings.add(number)
        return f"{match.group(0)} ({_RULING_GLOSS})"

    lifted = _RULING_ID.sub(gloss_ruling, lifted)

    already = set(re.findall(rf"\b({_TEAM_KEY}-\d+) \(", lifted))
    seen: set[str] = set(already)

    def gloss_ticket(match: re.Match[str]) -> str:
        ticket = match.group(1)
        if ticket in seen or ticket.split("-")[0] in _NOT_TICKETS:
            return ticket
        seen.add(ticket)
        title = (glossary or {}).get(ticket)
        return f"{ticket} ({title or _TICKET_GLOSS})"

    lifted = _TICKET_ID.sub(gloss_ticket, lifted)
    return _HOLE_PATTERN.sub(lambda m: holes[int(m.group(1))], lifted)
