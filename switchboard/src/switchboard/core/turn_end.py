"""CC8: a turn that ends asking permission (spec 2026-11-04-cc8 D1).

Pure and deterministic: no model call, no I/O. `classify` reads only the
closing of a turn's final message and says whether it ends with a
permission question ("Shall I add tests?"), options with no choice made,
or a recommendation the agent did not carry out. Core's response (one
message in the same session) is core/turn_nudge.py."""

import re
from dataclasses import dataclass
from typing import Any, Literal

Kind = Literal["permission", "recommendation", "options"]

NUDGE = (
    "You ended by asking permission for work that's in scope. Decide and do it "
    "now, or say exactly what you need from the operator and why only they can "
    "decide."
)
NUDGE_AWAY = (
    "The operator is away and will not answer for hours. You ended by asking "
    "permission for work that's in scope. Decide and do it now, or say exactly "
    "what you need from the operator and why only they can decide. Do not stop "
    "again to ask for anything you can decide yourself."
)
SENTENCE_MAX = 200


@dataclass(frozen=True)
class Match:
    kind: Kind
    phrase: str  # what matched, lower case ("shall i")
    sentence: str  # the closing sentence it is in, at most SENTENCE_MAX


_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_INLINE = re.compile(r"`[^`\n]*`")
_EMPHASIS = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")
_SENT_END = re.compile(r"(?<=[.!?])\s+")

_PERMISSION = re.compile(
    r"\b(?:shall (?:i|we)|should (?:i|we)|(?:would you like|do you want|want) me to"
    r"|let me know (?:if|whether)|can i go ahead|ok(?:ay)? to (?:proceed|continue)"
    r"|i can\b.*\bif you(?:'d| would)? (?:like|want|prefer))\b",
    re.I,
)
_BARE = re.compile(r"^(?:proceed|go ahead|continue|ok to proceed)\?$", re.I)
_COURTESY_ASK = re.compile(
    r"let me know if (?:you have|there are) any "
    r"(?:questions|concerns|feedback|thoughts)"
    r"|let me know if (?:anything|something) (?:else )?"
    r"(?:breaks|fails|comes up|goes wrong)"
    r"|let me know if you need anything",
    re.I,
)
_RECOMMEND = re.compile(
    r"^(?:recommended|recommendation)\s*:|\bi(?: would|'d)? recommend\b"
    r"|\bmy recommendation is\b|\bi(?: would|'d) suggest\b",
    re.I,
)
_FOLLOW_UP = re.compile(
    r"follow-?up|out of scope|separate (?:pr|task|issue|change)|\blater\b|\bfuture\b",
    re.I,
)
_DID_IT = re.compile(
    r"^done\b|\bi did\b"
    r"|\bi(?:'ve| have) (?:done|applied|implemented|made|added|switched)"
    r"|\bnow uses\b",
    re.I,
)
_OPTION_LINE = re.compile(
    r"^\s*(?:[-*•]\s*)?(?:option\s+[a-z0-9]+\b|\(?[a-d1-4][.)]\s)", re.I
)
_LABELLED = re.compile(r"^\s*(?:[-*•]\s*)?option\s+[a-z0-9]+\b", re.I)
_OPTION_CUE = re.compile(
    r"\b(?:options?|either|which|choose|prefer|approach(?:es)?)\b", re.I
)
_CHOSE = re.compile(
    r"\b(?:i (?:chose|picked|went with|took|implemented)"
    r"|i(?:'ll| will|'m| am) going with"
    r"|i(?:'ll| will) go with|going with|decision:|i(?:'ve| have) gone with)",
    re.I,
)


def _clean(text: str) -> list[str]:
    """The message's paragraphs without code, quotes or emphasis marks."""
    text = _INLINE.sub("", _FENCE.sub("", text or ""))
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith(">")]
    text = _EMPHASIS.sub(r"\2", "\n".join(lines))
    paras = [p.strip() for p in re.split(r"\n\s*\n", text)]
    return [p for p in paras if p]


def _sentences(para: str) -> list[str]:
    out: list[str] = []
    for line in para.splitlines():
        out += [s.strip() for s in _SENT_END.split(line.strip()) if s.strip()]
    return out


def _courtesy(sentence: str) -> bool:
    return not sentence.endswith("?") and len(sentence.split()) <= 3


def _closing(paras: list[str]) -> list[str]:
    """The closing sentences: the last sentence, with the run of questions
    before it, after trailing courtesy lines ("Thanks!")."""
    sents = [s for p in paras for s in _sentences(p)]
    while sents and _courtesy(sents[-1]):
        sents.pop()
    if not sents:
        return []
    tail = [sents.pop()]
    while sents and sents[-1].endswith("?") and tail[0].endswith("?"):
        tail.insert(0, sents.pop())
    return tail


def _cut(sentence: str) -> str:
    return sentence[:SENTENCE_MAX]


def _permission(paras: list[str]) -> Match | None:
    for s in _closing(paras):
        if _BARE.match(s):
            return Match("permission", s.rstrip("?").lower(), _cut(s))
        m = _PERMISSION.search(s)
        if m is None or _COURTESY_ASK.search(s):
            continue
        phrase = m.group(0).lower()
        if phrase.startswith(("let me know", "i can")) or s.endswith("?"):
            if phrase.startswith("i can"):
                phrase = "if you'd like"
            return Match("permission", phrase, _cut(s))
    return None


def _tail_paras(paras: list[str]) -> list[str]:
    """The last paragraph, and the one before it when the last is a list or
    the one before ends with a colon."""
    if len(paras) >= 2 and (
        paras[-2].rstrip().endswith(":") or _OPTION_LINE.match(paras[-1])
    ):
        return paras[-2:]
    if len(paras) >= 3 and _OPTION_LINE.match(paras[-2]):
        return paras[-3:]
    return paras[-1:]


def _options(paras: list[str]) -> Match | None:
    tail = _tail_paras(paras)
    lines = [ln for p in tail for ln in p.splitlines()]
    opts = [ln.strip() for ln in lines if _OPTION_LINE.match(ln)]
    if len(opts) < 2:
        return None
    labelled = sum(1 for ln in opts if _LABELLED.match(ln)) >= 2
    prose = " ".join(ln for ln in lines if not _OPTION_LINE.match(ln))
    if not labelled and not _OPTION_CUE.search(prose):
        return None
    if _CHOSE.search("\n".join(lines)):
        return None
    closing = _closing(tail) or [opts[-1]]
    return Match("options", "options", _cut(closing[-1]))


def _recommendation(paras: list[str]) -> Match | None:
    sents = [s for p in _tail_paras(paras) for s in _sentences(p)]
    for i, s in enumerate(sents):
        m = _RECOMMEND.search(s)
        if m is None or _FOLLOW_UP.search(s):
            continue
        if any(_DID_IT.search(after) for after in sents[i + 1 :]):
            continue
        return Match("recommendation", m.group(0).lower().rstrip(" :"), _cut(s))
    return None


def classify(text: str) -> Match | None:
    """Whether the turn's final message ends asking instead of deciding."""
    paras = _clean(text)
    if not paras:
        return None
    return _permission(paras) or _options(paras) or _recommendation(paras)


def nudge_text(match: Match, *, away: bool) -> str:
    """The one message Core sends (spec D4, D6)."""
    head = NUDGE_AWAY if away else NUDGE
    return f'{head}\n\nYour message ended with: "{match.sentence}"'


def cap(settings: Any, *, away: bool) -> int:
    """How many nudges a run may get (`turn_end` settings); 0 when off."""
    if not settings.nudge:
        return 0
    return settings.max_nudges_away if away else settings.max_nudges_per_run
