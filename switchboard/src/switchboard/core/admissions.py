"""029: a pass that admits a failure (spec 2026-11-04-029 D1, D2).

Pure and deterministic: no model call, no I/O. `scan` reads a verdict's or
a summary's text, sentence by sentence, for admissions ("could not verify",
"fails on CI", "pre-existing bug", "caveat", "skipped"); `claims_pass`
says whether a builder's summary claims the tests pass. The phrase list is
Core text, versioned with the prompts (`VERSION`); Core's response is
compose/admission_check.py."""

import re
from dataclasses import dataclass, field

VERSION = "029.1"
LINE_MAX = 200


@dataclass(frozen=True)
class Admission:
    family: str  # unverified | failure | caveat | skipped
    phrase: str  # what matched, lower case
    line: str  # the sentence it is in, at most LINE_MAX


@dataclass(frozen=True)
class Inherited:
    """028's inherited failures of a task: check names and failing ids."""

    names: frozenset[str] = field(default_factory=frozenset)
    ids: frozenset[str] = field(default_factory=frozenset)

    @property
    def any(self) -> bool:
        return bool(self.names or self.ids)


_NOT = (
    r"(?:could not|couldn't|could n't|cannot|can't|can not|was unable to"
    r"|were unable to|unable to|was not able to|wasn't able to|did not|didn't"
    r"|have not|haven't)"
)
_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "unverified",
        re.compile(
            rf"\b{_NOT}\s+(?:fully\s+)?(?:verify|confirm|test|run|check|reproduce)\b",
            re.I,
        ),
    ),
    (
        "unverified",
        re.compile(
            r"\b(?:cannot|can't|can not|could not|couldn't)\s+be\s+"
            r"(?:verified|tested|confirmed|checked)\b",
            re.I,
        ),
    ),
    ("unverified", re.compile(r"\bnot\s+(?:been\s+)?(?:verified|tested)\b", re.I)),
    ("unverified", re.compile(r"\b(?:unverified|untested)\b", re.I)),
    (
        "failure",
        re.compile(r"\b(?:fail|fails|failing|failed|breaks|broke|broken)\s+on\b", re.I),
    ),
    ("failure", re.compile(r"\bstill\s+(?:fails|failing|broken)\b", re.I)),
    (
        "failure",
        re.compile(
            r"\b(?:tests?|checks?|build|ci|suite|jobs?)\s+(?:still\s+)?(?:is\s+|are\s+)?"
            r"(?:fail|fails|failed|failing)\b",
            re.I,
        ),
    ),
    ("failure", re.compile(r"\bis\s+broken\b", re.I)),
    ("caveat", re.compile(r"\bcaveats?\b", re.I)),
    ("skipped", re.compile(r"\b(?:skipped|skipping)\b", re.I)),
)
_PRE_EXISTING = re.compile(r"\bpre-?existing\b", re.I)
_FAILURE_WORD = re.compile(r"\b(?:bug|fail\w*|error|issue|broken|flak\w*)\b", re.I)
_COUNT = re.compile(r"\b\d+\s+skipped\b", re.I)
_NEGATION = re.compile(r"\b(?:no|not|none|nothing|without|zero|never)\b", re.I)
_FIXED = re.compile(
    r"\b(?:fix|fixes|fixed|fixing|used to|previously|the old code"
    r"|before (?:this|the) (?:change|fix|pr))\b",
    re.I,
)
_SAYS_INHERITED = re.compile(
    r"\bpre-?existing\b|\binherited\b|\bon (?:main|master|the base|base)\b"
    r"|\balready fail|\balso fails\b",
    re.I,
)
_PASS = re.compile(
    r"\ball (?:the |\d+ )?(?:tests?|checks?|specs?)"
    r" (?:pass|passed|passes|are passing)\b"
    r"|\btests? (?:all )?(?:pass|passed|passes)\b|\ball green\b|\bci (?:is )?green\b"
    r"|\beverything pass(?:es|ed)\b",
    re.I,
)
_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_INLINE = re.compile(r"`[^`\n]*`")
_SENT_END = re.compile(r"(?<=[.!?;])\s+")
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def _sentences(text: str) -> list[str]:
    """The text's sentences, without code, quoted lines or list marks."""
    text = _INLINE.sub("", _FENCE.sub("", (text or "").replace("\u2019", "'")))
    out: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith(">"):
            continue
        line = _BULLET.sub("", line).strip()
        out += [s.strip() for s in _SENT_END.split(line) if s.strip()]
    return out


def _negated(sentence: str, start: int) -> bool:
    """A no/not/nothing… in the three words before the match."""
    before = sentence[:start].split()[-3:]
    return bool(_NEGATION.search(" ".join(before)))


def _excused(family: str, sentence: str, inherited: Inherited | None) -> bool:
    if family != "failure":
        return False
    if _FIXED.search(sentence):
        return True  # about the bug this change fixes
    if inherited is None or not inherited.any:
        return False
    if _SAYS_INHERITED.search(sentence):
        return True
    return any(x and x in sentence for x in (*inherited.names, *inherited.ids))


def _match(sentence: str, inherited: Inherited | None) -> Admission | None:
    cut = sentence[:LINE_MAX]
    for family, pattern in _PATTERNS:
        for m in pattern.finditer(sentence):
            if _negated(sentence, m.start()):
                continue
            near = sentence[max(0, m.start() - 12) : m.end()]
            if family == "skipped" and _COUNT.search(near):
                continue
            if _excused(family, sentence, inherited):
                continue
            return Admission(family, m.group(0).lower(), cut)
    pre = _PRE_EXISTING.search(sentence)
    if (
        pre is not None
        and _FAILURE_WORD.search(sentence)
        and not _negated(sentence, pre.start())
        and not _excused("failure", sentence, inherited)
    ):
        return Admission("failure", "pre-existing", cut)
    return None


def scan(text: str, inherited: Inherited | None = None) -> list[Admission]:
    """Every sentence of `text` that admits a failure (one per sentence)."""
    out = []
    for s in _sentences(text):
        if (a := _match(s, inherited)) is not None:
            out.append(a)
    return out


def claims_pass(text: str) -> bool:
    """The text claims the tests pass ("all tests pass", "CI is green")."""
    for s in _sentences(text):
        for m in _PASS.finditer(s):
            if not _negated(s, m.start()):
                return True
    return False
